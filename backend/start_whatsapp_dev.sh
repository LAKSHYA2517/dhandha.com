#!/bin/bash
# Starts (or confirms) everything needed for the WhatsApp bot to work locally:
# MongoDB, the FastAPI backend, and the ngrok tunnel Meta needs to reach it.
#
# Usage: ./start_whatsapp_dev.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "== MongoDB =="
if nc -z localhost 27017 2>/dev/null; then
  echo "  already running"
else
  brew services start mongodb-community@7.0
  sleep 2
fi

echo "== Backend (FastAPI) =="
if curl -fsS http://localhost:8000/api/health >/dev/null 2>&1; then
  echo "  already running"
else
  source venv/bin/activate
  nohup uvicorn app.main:app --host 0.0.0.0 --port 8000 > /tmp/fastapi.log 2>&1 &
  echo "  started (pid $!)"
  sleep 3
fi
curl -fsS http://localhost:8000/api/health && echo

echo "== ngrok tunnel =="
if curl -fsS http://localhost:4040/api/tunnels >/dev/null 2>&1; then
  echo "  already running"
else
  nohup ngrok http 8000 --log=stdout > /tmp/ngrok.log 2>&1 &
  echo "  started (pid $!)"
  sleep 4
fi

NGROK_URL=$(curl -fsS http://localhost:4040/api/tunnels | python3 -c '
import json, sys
tunnels = json.load(sys.stdin).get("tunnels", [])
https = next((t["public_url"] for t in tunnels if t.get("public_url", "").startswith("https://")), None)
if not https:
    raise SystemExit("No HTTPS ngrok tunnel found")
print(https)
')
echo "  public URL: $NGROK_URL"

echo
echo "== Webhook handshake test =="
VERIFY_TOKEN=$(./venv/bin/python -c 'from app.core.config import settings; print(settings.whatsapp_verify_token or "")')
if [ -z "$VERIFY_TOKEN" ]; then
  echo "  FAILED — WHATSAPP_VERIFY_TOKEN is missing from backend/.env"
  exit 1
fi
RESPONSE=$(curl -sG "$NGROK_URL/api/whatsapp/webhook" \
  --data-urlencode "hub.mode=subscribe" \
  --data-urlencode "hub.verify_token=$VERIFY_TOKEN" \
  --data-urlencode "hub.challenge=check123")
if [ "$RESPONSE" = "check123" ]; then
  echo "  OK — webhook responding correctly"
else
  echo "  FAILED — got: $RESPONSE"
fi

echo
echo "== WhatsApp configuration =="
curl -fsS http://localhost:8000/api/whatsapp/status && echo

APP_SECRET=$(./venv/bin/python -c 'from app.core.config import settings; print("set" if settings.whatsapp_app_secret else "")')
if [ -z "$APP_SECRET" ]; then
  echo "  WARNING: set WHATSAPP_APP_SECRET in backend/.env before using this public URL in Meta."
fi

echo
echo "Done. In Meta Developers > WhatsApp > Configuration, set the callback URL to:"
echo "  $NGROK_URL/api/whatsapp/webhook"
echo "Use the same WHATSAPP_VERIFY_TOKEN from backend/.env, then subscribe to the 'messages' webhook field."
echo "If ngrok is restarted, repeat this script and update Meta with the new URL."
