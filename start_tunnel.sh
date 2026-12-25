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
DRY_RUN=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [--host HOST] [--port PORT] [--dry-run] [-h|--help]

Starts a Cloudflare Tunnel pointing to the local CallPilot Twilio bridge.
Reads defaults from .env.local (BRIDGE_HOST, BRIDGE_PORT, CLOUDFLARED_TUNNEL_TOKEN).
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host)
      HOST="$2"
      shift 2
      ;;
    --port)
      PORT="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

CLOUDFLARED_BIN="$(command -v cloudflared || true)"
if [[ -z "${CLOUDFLARED_BIN}" && -x /opt/homebrew/bin/cloudflared ]]; then
  CLOUDFLARED_BIN="/opt/homebrew/bin/cloudflared"
fi
if [[ -z "${CLOUDFLARED_BIN}" ]]; then
  echo "[ERROR] cloudflared not found. Install with: brew install cloudflared" >&2
  exit 127
fi

TARGET_URL="http://${HOST}:${PORT}"

if [[ -n "${CLOUDFLARED_TUNNEL_TOKEN:-}" ]]; then
  CMD=("${CLOUDFLARED_BIN}" tunnel --no-autoupdate run --token "${CLOUDFLARED_TUNNEL_TOKEN}")
  echo "[CallPilot] Starting named Cloudflare Tunnel -> ${TARGET_URL}"
else
  CMD=("${CLOUDFLARED_BIN}" tunnel --no-autoupdate --url "${TARGET_URL}")
  echo "[CallPilot] Starting quick Cloudflare Tunnel -> ${TARGET_URL}"
  echo "[CallPilot] After tunnel URL appears, start bridge with:"
  echo "  set -a && source \"${ENV_FILE}\" && set +a && python3 \"${PROJECT_DIR}/engine/twilio_bridge.py\" --host \"${HOST}\" --port \"${PORT}\" --public-url \"https://<your-tunnel>.trycloudflare.com\""
  echo "[CallPilot] Twilio Voice Webhook URL: POST https://<your-tunnel>.trycloudflare.com/twiml"
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
  printf '[DRY-RUN] Command:'
  printf ' %q' "${CMD[@]}"
  printf '\n'
  exit 0
fi

exec "${CMD[@]}"
