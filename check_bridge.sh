#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-${PROJECT_DIR}/.env.local}"

if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
  set +a
fi

HOST="${BRIDGE_HOST:-127.0.0.1}"
PORT="${BRIDGE_PORT:-8765}"
BRIDGE_PID=""

cleanup() {
  if [[ -n "${BRIDGE_PID}" ]] && kill -0 "${BRIDGE_PID}" 2>/dev/null; then
    kill "${BRIDGE_PID}" 2>/dev/null || true
    wait "${BRIDGE_PID}" 2>/dev/null || true
  fi
}
trap cleanup EXIT

echo "[1/4] Checking runtime & cloudflared..."
python3 -c "import aiohttp; print('  python3 + aiohttp OK:', aiohttp.__version__)"
CLOUDFLARED_BIN="$(command -v cloudflared || echo /opt/homebrew/bin/cloudflared)"
"${CLOUDFLARED_BIN}" --version | sed 's/^/  /'

echo "[2/4] Checking .env.local keys (values redacted)..."
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "  [WARN] ${ENV_FILE} not found"
else
  for key in TWILIO_ACCOUNT_SID TWILIO_AUTH_TOKEN TWILIO_FROM_NUMBER LLM_API_URL LLM_API_KEY LLM_MODEL; do
    val="${!key:-}"
    if [[ -z "${val}" || "${val}" == *xxxx* || "${val}" == your_* ]]; then
      echo "  ${key}: placeholder/unset"
    else
      echo "  ${key}: configured"
    fi
  done
fi

echo "[3/4] Running bridge unit tests..."
(cd "${PROJECT_DIR}/engine" && env -u TWILIO_ACCOUNT_SID -u TWILIO_AUTH_TOKEN -u TWILIO_FROM_NUMBER python3 -m unittest test_twilio_bridge.py -v)

echo "[4/4] Probing local bridge (/health and /twiml)..."
BASE_URL="http://${HOST}:${PORT}"
if ! curl -fsS --max-time 2 "${BASE_URL}/health" >/dev/null 2>&1; then
  CHECK_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
  BASE_URL="http://127.0.0.1:${CHECK_PORT}"
  python3 "${PROJECT_DIR}/engine/twilio_bridge.py" --host 127.0.0.1 --port "${CHECK_PORT}" --public-url "https://local-check.trycloudflare.com" >/tmp/callpilot_bridge_check.log 2>&1 &
  BRIDGE_PID="$!"
  for _ in $(seq 1 25); do
    if curl -fsS --max-time 1 "${BASE_URL}/health" >/dev/null 2>&1; then
      break
    fi
    sleep 0.2
  done
fi

HEALTH_JSON="$(curl -fsS --max-time 5 "${BASE_URL}/health")"
echo "  GET /health -> ${HEALTH_JSON}"
python3 -c 'import json,sys; d=json.loads(sys.argv[1]); assert d.get("ok") is True and d.get("service")=="callpilot-twilio-bridge", d' "${HEALTH_JSON}"

TWIML_XML="$(curl -fsS --max-time 5 -X POST "${BASE_URL}/twiml")"
echo "  POST /twiml -> ${TWIML_XML}"
python3 -c 'import sys; xml=sys.argv[1]; assert "<ConversationRelay" in xml and "/ws/relay" in xml, xml' "${TWIML_XML}"

echo "[PASS] CallPilot local bridge self-check succeeded."
