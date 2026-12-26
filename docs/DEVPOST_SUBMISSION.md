# Twilio Voice AI Hackathon — Devpost Submission

> **Competition**: [Twilio Voice AI Hackathon](https://twilio.devpost.com/) (`$30,000` cash prize pool)  
> **Deadline**: `2027-01-25 17:00 PT` (`2027-01-26 09:00 BJT`)  
> **Winner Announcement**: `2027-02-19 14:00 PT` (`2027-02-20 06:00 BJT`) via Devpost Email  
> **Track**: **Track 1: The Voice AI Agent**  
> **Live Virtual Phone Demo**: https://callpilot.tomyi.cn  
> **Repository**: https://github.com/tomyiyi/CallPilot (MIT License)

---

## Project Title
**CallPilot v2.1 — Real-Time Twilio ConversationRelay & Gemini 4 Live Voice AI Agent**

## Tagline
A bilingual voice AI agent pairing Twilio ConversationRelay with Gemini 4 Live native audio (`0.61s` TTFB), barge-in, DTMF & voice hang-up.

---

## Inspiration
Most AI phone demos sound great in quiet browser sandboxes and break on real phone lines: callers interrupt mid-sentence, IVR menus expect keypad digits, and slow STT → LLM → TTS pipelines create awkward pauses. We extended **CallPilot** (originally a native macOS Bluetooth HFP calling workbench) into a dual-path, real-time **Twilio ConversationRelay + Gemini 4 Live** voice agent that feels responsive, natural, and genuinely pleasant to call.

## What It Does
- **Twilio ConversationRelay PSTN Bridge (`POST /twiml` + `WS /ws/relay`)**: Bridges Twilio `<Connect><ConversationRelay>` bidirectional WebSockets directly to OpenAI-compatible LLMs (`gemini-3.5-flash-lite`), handling `setup`, `prompt`, `interrupt`, `dtmf` (`0` = human operator handoff), and `[END_CALL]` → `{"type": "end"}`.
- **Gemini 4 Live Native Audio Virtual Phone (`GET /` / `/demo` + `WS /ws/live`)**: Streams 16 kHz PCM from the browser mic to `models/gemini-4-live` and plays back 24 kHz native PCM audio with **`0.61s` first-audio TTFB** and **`350ms` high-sensitivity end-of-speech AAD** (`END_SENSITIVITY_HIGH`).
- **Natural Barge-In & Voice Hang-Up**: Callers can speak over the AI to interrupt immediately (`interrupted` event clears playback buffer). Saying *"hang up"*, *"goodbye"*, *"挂断"*, or *"再见"* triggers clean farewell audio followed by `end_call` auto-disconnect.
- **One-Click Outbound Calling (`POST /outbound`)**: Triggers real outbound calls via the Twilio Calls REST API with E.164 validation and strictly server-side credentials.
- **Bilingual Titanium iPhone UI (`EN / 中文`)**: Features a custom luminous liquid-glass orb reacting to live audio amplitude, Dynamic Island call status, live caption bubble, in-phone 12-key DTMF pad, dual-theme toggle (`Warm Paper` / `Dark`), `Chat` vs `Twilio JSON` stream tabs, and `Export JSON` call transcript download.

## How We Built It
- **Telephony & Relay**: Twilio Voice + `<Connect><ConversationRelay>` (One Console live webhook saved at `POST https://callpilot.tomyi.cn/twiml`).
- **Tunnel**: Permanent Cloudflare named tunnel (`callpilot-m5`, `--protocol http2`) exposing `https://callpilot.tomyi.cn` with zero port forwarding.
- **Backend (`engine/twilio_bridge.py`)**: Pure `aiohttp` + Python stdlib server exposing:
  - `GET /` & `GET /demo` — Bilingual Titanium iPhone virtual phone console
  - `GET /health` — Redacted liveness & config readiness endpoint
  - `GET/POST /twiml` — XML-escaped valid TwiML returning `wss://callpilot.tomyi.cn/ws/relay`
  - `WS /ws/relay` — Twilio ConversationRelay session handler
  - `WS /ws/live` — Server-side native-audio proxy to `models/gemini-4-live` (API key never leaves server)
  - `POST /outbound` — Authenticated Twilio Calls API trigger
- **Assets**: Custom liquid-glass orb artwork generated via Nano Banana (`engine/orb_512.png`) and optimized CallPilot app logo (`engine/logo_128.png`).
- **Verification**:
  - `engine/test_twilio_bridge.py`: `5/5` unit tests passing (`0.026s`).
  - Live HTTPS/WSS smoke tests passing across `/health`, `/twiml`, `/ws/relay`, `/ws/live`, and voice hang-up (`end_call`).
  - Real Twilio outbound test call verified (`CA420a8fd3e2f860127e15482ee615229c`, `status: ringing`, `from: +17372508034`).

## Challenges We Ran Into
1. **Eliminating multi-stage cascade latency**: Initial browser STT → LLM → Edge-TTS tests took `~13.7s` end-to-end. Switching the virtual phone to `models/gemini-4-live` native audio + `2048`-sample streaming + `silenceDurationMs: 350` cut first-audio TTFB to **`0.61s`**.
2. **Model availability & tunnel transport**: `gemini-2.5-flash` returned HTTP `404` for new keys (migrated to `gemini-3.5-flash-lite` for `/ws/relay`), and anonymous quick tunnels hit HTTP `429 (1015)` (replaced with a permanent `--protocol http2` named Cloudflare tunnel).
3. **Clean voice-triggered disconnect**: Added explicit `[END_CALL]` marker stripping + bilingual hang-up keyword fallback so spoken farewells cleanly stop the mic and close the session.

## Accomplishments We're Proud Of
- Zero bloated framework stack — readable, reproducible Python (`aiohttp` + stdlib).
- Sub-second (`0.61s`) native-audio live demo paired with verified Twilio ConversationRelay telephony.
- Clean MIT open-source repository with zero secrets committed (`.env.local` mode `0600`, gitignored).

## Architecture Write-up (`[OPTIONAL]` Bonus Section)
CallPilot runs a **Dual-Path Hybrid Voice Bus** so both cloud telephony (`Twilio ConversationRelay` + browser `Gemini 4 Live`) and native desktop Bluetooth HFP calls execute the exact same `create_booking` tool contract and persist into one shared store (`~/.local/share/callpilot/bookings.json`):

```mermaid
flowchart LR
  Caller["PSTN Caller / Judge"] -->|"POST /twiml"| Bridge["engine/twilio_bridge.py (aiohttp)"]
  Browser["Virtual iPhone (/demo)"] -->|"WSS /ws/live (16k/24k PCM)"| Bridge
  Bridge -->|"WS /ws/relay"| Relay["Twilio ConversationRelay (gemini-3.5-flash-lite)"]
  Bridge -->|"0.61s TTFB"| Live["models/gemini-4-live"]
  Mac["CallPilot.app (macOS HFP + Real SIM)"] -->|"create_booking"| Store["bookings.json (CP-xxxxx)"]
  Live -->|"create_booking"| Store
  Relay -->|"end / dtmf / interrupt"| Bridge
  Store -->|"GET /api/bookings"| Browser
```

### Target Audience & Real-World Impact
- Built for **cross-border multilingual SMBs** (dental/medical clinics, e-commerce support desks, real-estate viewings, restaurants) serving callers across **English, Mandarin, and Cantonese**.
- Every demo call produces a **verifiable, persisted booking confirmation (`CP-xxxxx`)** visible immediately in the `Bookings` tab (`GET /api/bookings`) and exportable as structured JSON.

### Testing Access (No Login Wall)
- **Interactive Virtual Phone**: https://callpilot.tomyi.cn (tap the green **Call** button, try the 6 commercial scenarios, switch `EN / 中文`, view real `CP-xxxxx` orders in the **Bookings** tab, inspect raw frames in **Twilio JSON**, or press `0` for human operator handoff).
- **Standard Agent Discovery**: https://callpilot.tomyi.cn/.well-known/agent.json (`schema_version: "0.3"`, CORS `*`).
- **Twilio Webhook / Health**: `POST https://callpilot.tomyi.cn/twiml` · `GET https://callpilot.tomyi.cn/health`.
- **Cloud Run Ready**: Includes zero-secret `Dockerfile` & `.dockerignore` for instant serverless deployment (`PORT=8080`).

## Demo Video (`< 3 min`)
- Local rendered asset: `docs/CallPilot_Twilio_Hackathon_Demo_v3.mp4` (`1920x1080`, `86.27s`, H.264 + AAC 48kHz, live call in the first `15.78s`, narrated with real `models/gemini-4-live` `Puck` & `Aoede` voices, bright Nano Banana hero closing frame).
- YouTube URL: https://youtu.be/VkpPew8dIok
