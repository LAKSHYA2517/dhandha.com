import logging
import os
import time
import uuid
from datetime import datetime, timezone

from beanie import PydanticObjectId
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from app.ai_services.multimodal import parse_document_image
from app.ai_services.pii_masking import mask_dict, redact_image_for_llm
from app.core.deps import CurrentUser, get_current_user
from app.models.company import Company
from app.models.document import ComplianceDocument, DocumentType
from app.schemas.multimodal import ExtractedCertificateData
from app.services.document_compliance import recompute_company_rci

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/upload", tags=["upload"])
documents_router = APIRouter(prefix="/api/documents", tags=["documents"])

# backend/private_uploads: deliberately outside the public /uploads mount.
# Files are only reachable through GET /api/documents/{id}/file (owner/admin).
DOCUMENTS_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "..", "private_uploads")
ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
MAX_FILE_SIZE = 5 * 1024 * 1024


async def _extract_from_image(image_bytes: bytes, mime_type: str) -> dict:
    """Best-effort AI extraction, for display only — the form's type and expiry
    stay authoritative. Returns {} if the image can't be redacted (strict PII
    mode) or the LLM call fails, so the upload itself never fails because of it."""
    safe_bytes = await redact_image_for_llm(image_bytes, mime_type)
    if safe_bytes is None:
        return {}
    try:
        extracted = await parse_document_image(safe_bytes, mime_type)
    except Exception:
        logger.exception("Certificate extraction failed; storing the upload without extracted data")
        return {}
    return mask_dict(extracted.model_dump())


@router.post("", status_code=201)
async def upload_document(
    type: DocumentType = Form(...),
    expiry_date: str = Form(...),
    document: UploadFile | None = File(None),
    current_user: CurrentUser = Depends(get_current_user),
):
    company = await Company.find_one(Company.user_id == current_user.id)
    if not company:
        raise HTTPException(status_code=400, detail="Create a company profile first")

    expiry = datetime.fromisoformat(expiry_date).replace(tzinfo=timezone.utc)
    file_name, original_name, mime_type, file_size = "", "No file attached", None, 0
    extracted_data = {}

    if document is not None:
        ext = os.path.splitext(document.filename or "")[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(status_code=400, detail="Only PDF and image files allowed")
        contents = await document.read()
        if len(contents) > MAX_FILE_SIZE:
            raise HTTPException(status_code=400, detail="File too large (max 5MB)")

        os.makedirs(DOCUMENTS_DIR, exist_ok=True)
        file_name = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:9]}{ext}"
        with open(os.path.join(DOCUMENTS_DIR, file_name), "wb") as f:
            f.write(contents)
        original_name = document.filename
        mime_type = document.content_type
        file_size = len(contents)

        # PDFs are stored with the form fields only; the extraction pipeline is image-based.
        if ext in IMAGE_EXTENSIONS:
            extracted_data = await _extract_from_image(contents, mime_type or "image/jpeg")

    doc = ComplianceDocument(
        company_id=company.id,
        user_id=current_user.id,
        type=type,
        file_name=file_name,
        original_name=original_name,
        mime_type=mime_type,
        file_size=file_size,
        issuing_authority=extracted_data.get("issuer"),
        expiry_date=expiry,
        is_valid=expiry > datetime.now(timezone.utc),
        extracted_data=extracted_data,
    )
    await doc.insert()

    result = await recompute_company_rci(company)
    return {"success": True, "document": doc, "extractedData": extracted_data, "rci_score": result.rci_score}


@router.get("/my-documents")
async def get_my_documents(current_user: CurrentUser = Depends(get_current_user)):
    company = await Company.find_one(Company.user_id == current_user.id)
    if not company:
        return {"success": True, "documents": []}

    docs = await ComplianceDocument.find(ComplianceDocument.company_id == company.id).to_list()
    return {"success": True, "documents": docs}


@documents_router.post("/extract", response_model=ExtractedCertificateData)
async def extract_document(
    file: UploadFile = File(...),
    current_user: CurrentUser = Depends(get_current_user),
):
    mime_type = file.content_type or "image/jpeg"
    image_bytes = await redact_image_for_llm(await file.read(), mime_type)
    if image_bytes is None:
        raise HTTPException(
            status_code=422,
            detail="We couldn't read this document clearly enough to protect personal data on it. "
                   "Please upload a sharper, well-lit photo.",
        )
    return await parse_document_image(image_bytes, mime_type)


@documents_router.get("/{document_id}/file")
async def download_document(document_id: PydanticObjectId, current_user: CurrentUser = Depends(get_current_user)):
    doc = await ComplianceDocument.get(document_id)
    # Same 404 for "doesn't exist" and "not yours", so document IDs can't be probed.
    if not doc or (doc.user_id != current_user.id and current_user.role != "admin"):
        raise HTTPException(status_code=404, detail="Document not found")

    # basename() guards against a stored file_name ever containing a path.
    path = os.path.join(DOCUMENTS_DIR, os.path.basename(doc.file_name))
    if not doc.file_name or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="No file stored for this document")
    return FileResponse(path, media_type=doc.mime_type, filename=doc.original_name)
