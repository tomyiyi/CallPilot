# AGENTS.md — CallPilot

Guidance for AI coding agents (including Google Antigravity Remote Agents) working in this repository.

## Project Overview
CallPilot is a bilingual (`EN / 中文`) real-time Voice AI Agent built for Twilio ConversationRelay and Gemini 4 Live native audio (`24 kHz PCM`).

- Live demo: `https://callpilot.tomyi.cn`
- Public repo: `https://github.com/tomyiyi/CallPilot` (MIT License)
- Devpost submission: `https://devpost.com/software/callpilot-v2-1`

## Key Paths
- `engine/twilio_bridge.py` — HTTP/WebSocket bridge (`/health`, `/twiml`, `/ws/relay`, `/ws/live`, `/api/bookings`, `/.well-known/agent.json`, `/outbound`)
- `engine/demo.html` — Bilingual virtual iPhone console (`EN / 中文`, `Warm Paper` / `Dark` themes, `create_booking` confirmation card)
- `engine/test_twilio_bridge.py` — Unit tests for Twilio ConversationRelay bridge
- `docs/DEVPOST_SUBMISSION.md` — Competition narrative and live links

## Verify Changes
Run unit tests before committing:

```bash
PYTHONPATH=engine python3 -m unittest engine/test_twilio_bridge.py
```

## Security & Hygiene
- **Never commit secrets or local credential files** (`.env.local`, tokens, phone numbers, API keys).
- Keep all API keys strictly server-side via environment variables (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, `LLM_API_KEY`, `LLM_API_URL`, `LLM_MODEL`, `PUBLIC_URL`).
- For Antigravity Remote Agents, store any optional runtime secrets via `/credentials` (never in chat prompts or committed files).
- Preserve `/.well-known/agent.json` (`schema_version: "0.3"`) CORS headers (`Access-Control-Allow-Origin: *`).
