import hashlib
import hmac

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app.core.config import settings
from app.services.whatsapp_service import process_whatsapp_message

router = APIRouter(prefix="/api/whatsapp", tags=["whatsapp"])


@router.get("/webhook")
async def verify_webhook(
    hub_mode: str | None = Query(None, alias="hub.mode"),
    hub_verify_token: str | None = Query(None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(None, alias="hub.challenge"),
):
    if (
        settings.whatsapp_verify_token
        and hub_mode == "subscribe"
        and hub_verify_token
        and hmac.compare_digest(hub_verify_token, settings.whatsapp_verify_token)
    ):
        return PlainTextResponse(content=hub_challenge or "")
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@router.get("/status")
async def whatsapp_status():
    """Configuration-only readiness check. It deliberately never exposes secrets."""
    checks = {
        "access_token": bool(settings.whatsapp_access_token),
        "phone_number_id": bool(settings.whatsapp_phone_number_id),
        "verify_token": bool(settings.whatsapp_verify_token),
        "app_secret": bool(settings.whatsapp_app_secret),
    }
    return {
        "success": True,
        "configured": checks,
        "local_ready": all(checks[key] for key in ("access_token", "phone_number_id", "verify_token")),
        "public_webhook_ready": all(checks.values()),
        "note": (
            "Set WHATSAPP_APP_SECRET before exposing this webhook publicly."
            if not checks["app_secret"]
            else "Webhook signature verification is enabled."
        ),
    }


def _verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    if not settings.whatsapp_app_secret:
        return True  # signature verification not configured — skip (local/hackathon use)
    if not signature_header or not signature_header.startswith("sha256="):
        return False

    expected = hmac.new(settings.whatsapp_app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    provided = signature_header.removeprefix("sha256=")
    return hmac.compare_digest(expected, provided)


@router.post("/webhook")
async def receive_webhook(request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()

    if not _verify_signature(raw_body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Webhook body must be valid JSON") from exc

    # Return 200 immediately — Meta retries aggressively (and eventually disables
    # the webhook) if it doesn't get a fast response. Actual processing (LLM
    # calls, DB writes, outbound messages) happens after the response is sent.
    background_tasks.add_task(process_whatsapp_message, payload)
    return {"status": "received"}
