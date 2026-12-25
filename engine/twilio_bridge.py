#!/usr/bin/env python3
"""CallPilot Twilio ConversationRelay bridge (Track 1: The Voice AI Agent).

Provides:
- GET  /health    -> liveness & active config summary (no secrets)
- GET/POST /twiml -> Twilio TwiML <Connect><ConversationRelay/></Connect>
- WS   /ws/relay  -> Bidirectional ConversationRelay JSON protocol
                     (setup / prompt / interrupt / dtmf -> text / end)
- POST /outbound  -> Triggers a Twilio outbound call via REST API

All credentials are read strictly from environment variables:
  TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER
  LLM_API_URL (OpenAI-compatible /chat/completions), LLM_API_KEY, LLM_MODEL
"""

import argparse
import asyncio
import base64
import html
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Awaitable, Callable, Dict, List, Optional

from aiohttp import WSMsgType, web

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
log = logging.getLogger("callpilot.twilio")

DEFAULT_SYSTEM_PROMPT = (
    "You are CallPilot, a concise, natural, helpful phone AI assistant. "
    "Respond in 1-2 short spoken sentences suitable for a live phone call. "
    "Never use markdown, bullet lists, or emojis. "
    "When the caller explicitly wants to hang up and all tasks are done, "
    "end your final message with [END_CALL]."
)
DEFAULT_GREETING = "Hello, this is CallPilot. How can I help you today?"
END_CALL_MARKER = "[END_CALL]"


def build_twiml(
    ws_url: str,
    welcome_greeting: str = DEFAULT_GREETING,
    language: str = "en-US",
    tts_provider: str = "ElevenLabs",
    voice: str = "",
    dtmf_detection: bool = True,
) -> str:
    """Build valid Twilio TwiML for ConversationRelay."""
    attrs = [
        f'url="{html.escape(ws_url, quote=True)}"',
        f'welcomeGreeting="{html.escape(welcome_greeting, quote=True)}"',
        f'language="{html.escape(language, quote=True)}"',
        f'ttsProvider="{html.escape(tts_provider, quote=True)}"',
        f'dtmfDetection="{"true" if dtmf_detection else "false"}"',
    ]
    if voice:
        attrs.append(f'voice="{html.escape(voice, quote=True)}"')
    relay_tag = "<ConversationRelay " + " ".join(attrs) + " />"
    return f'<?xml version="1.0" encoding="UTF-8"?><Response><Connect>{relay_tag}</Connect></Response>'


def _default_ws_url(request: web.Request, public_url: str = "") -> str:
    if public_url:
        base = public_url.rstrip("/")
        if base.startswith("https://"):
            return "wss://" + base[len("https://"):] + "/ws/relay"
        if base.startswith("http://"):
            return "ws://" + base[len("http://"):] + "/ws/relay"
        return base + "/ws/relay"
    proto = "wss" if request.headers.get("X-Forwarded-Proto", request.scheme) == "https" else "ws"
    return f"{proto}://{request.host}/ws/relay"


class OpenAICompatLLM:
    """Minimal zero-extra-dep OpenAI-compatible chat/completions client."""

    def __init__(self, api_url: str, api_key: str, model: str, timeout: float = 20.0):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    async def reply(self, messages: List[Dict[str, str]]) -> str:
        if not self.api_url or not self.api_key:
            last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            return f"Got it. I heard you say: {last_user}. What would you like me to do next?"
        return await asyncio.to_thread(self._sync_call, messages)

    def _sync_call(self, messages: List[Dict[str, str]]) -> str:
        payload = json.dumps({
            "model": self.model,
            "messages": messages,
            "temperature": 0.4,
            "max_tokens": 180,
        }).encode("utf-8")
        req = urllib.request.Request(
            self.api_url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return (data["choices"][0]["message"]["content"] or "").strip()


class RelaySession:
    """Tracks one live Twilio ConversationRelay call session."""

    def __init__(
        self,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        llm_fn: Optional[Callable[[List[Dict[str, str]]], Awaitable[str]]] = None,
    ):
        self.call_sid: str = ""
        self.from_number: str = ""
        self.to_number: str = ""
        self.history: List[Dict[str, str]] = [{"role": "system", "content": system_prompt}]
        self.last_interrupted_utterance: str = ""
        self.llm_fn = llm_fn

    async def handle_event(self, event: Dict) -> List[Dict]:
        """Process one ConversationRelay inbound JSON event and return outbound frames."""
        etype = event.get("type", "")
        if etype == "setup":
            self.call_sid = str(event.get("callSid", ""))
            self.from_number = str(event.get("from", ""))
            self.to_number = str(event.get("to", ""))
            log.info("relay setup callSid=%s from=%s", self.call_sid, self.from_number)
            return []

        if etype == "interrupt":
            self.last_interrupted_utterance = str(event.get("utteranceUntilInterrupt", ""))
            log.info("relay interrupt callSid=%s at=%r", self.call_sid, self.last_interrupted_utterance[:60])
            return []

        if etype == "dtmf":
            digit = str(event.get("digit", "")).strip()
            if digit == "0":
                return [{"type": "text", "token": "Sure, transferring or connecting you to a human operator now.", "last": True}]
            return [{"type": "text", "token": f"I received keypad input {digit}.", "last": True}]

        if etype == "prompt":
            user_text = str(event.get("voicePrompt", "")).strip()
            if not user_text:
                return []
            self.history.append({"role": "user", "content": user_text})
            if len(self.history) > 25:
                self.history = [self.history[0]] + self.history[-24:]
            reply_text = await self.llm_fn(self.history) if self.llm_fn else f"Echo: {user_text}"
            should_end = END_CALL_MARKER in reply_text
            clean_reply = reply_text.replace(END_CALL_MARKER, "").strip()
            self.history.append({"role": "assistant", "content": clean_reply})
            frames: List[Dict] = []
            if clean_reply:
                frames.append({"type": "text", "token": clean_reply, "last": True})
            if should_end:
                frames.append({"type": "end", "handoffData": json.dumps({"reason": "completed"})})
            return frames

        return []


def trigger_outbound_call(
    to_number: str,
    twiml_url: str,
    account_sid: str,
    auth_token: str,
    from_number: str,
) -> Dict:
    """Create a Twilio outbound call pointing at twiml_url via REST API."""
    api_url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls.json"
    body = urllib.parse.urlencode({
        "To": to_number,
        "From": from_number,
        "Url": twiml_url,
    }).encode("utf-8")
    basic = base64.b64encode(f"{account_sid}:{auth_token}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        api_url,
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return {"ok": True, "call_sid": data.get("sid", ""), "status": data.get("status", "")}


def create_app(
    public_url: str = "",
    greeting: str = DEFAULT_GREETING,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    language: str = "en-US",
    tts_provider: str = "ElevenLabs",
    voice: str = "",
    llm_fn: Optional[Callable[[List[Dict[str, str]]], Awaitable[str]]] = None,
) -> web.Application:
    app = web.Application()
    if llm_fn is None:
        llm = OpenAICompatLLM(
            api_url=os.environ.get("LLM_API_URL", ""),
            api_key=os.environ.get("LLM_API_KEY", ""),
            model=os.environ.get("LLM_MODEL", "gpt-4o-mini"),
        )
        llm_fn = llm.reply

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "service": "callpilot-twilio-bridge",
            "mode": "conversation_relay",
            "twilio_configured": all(
                bool(os.environ.get(k))
                for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER")
            ),
            "llm_configured": bool(os.environ.get("LLM_API_URL") and os.environ.get("LLM_API_KEY")),
        })

    async def twiml(request: web.Request) -> web.Response:
        ws_url = _default_ws_url(request, public_url)
        xml = build_twiml(
            ws_url=ws_url,
            welcome_greeting=greeting,
            language=language,
            tts_provider=tts_provider,
            voice=voice,
        )
        return web.Response(text=xml, content_type="text/xml")

    async def ws_relay(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        session = RelaySession(system_prompt=system_prompt, llm_fn=llm_fn)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    event = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                for frame in await session.handle_event(event):
                    await ws.send_json(frame)
        finally:
            await ws.close()
        return ws

    async def outbound(request: web.Request) -> web.Response:
        account_sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
        auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        from_number = os.environ.get("TWILIO_FROM_NUMBER", "")
        if not (account_sid and auth_token and from_number):
            return web.json_response(
                {"ok": False, "error": "Missing TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, or TWILIO_FROM_NUMBER"},
                status=400,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)
        to_number = str(payload.get("to", "")).strip()
        if not to_number.startswith("+"):
            return web.json_response({"ok": False, "error": "'to' must be E.164 format, e.g. +14155551234"}, status=400)
        twiml_url = (public_url.rstrip("/") + "/twiml") if public_url else str(request.url.with_path("/twiml"))
        try:
            res = await asyncio.to_thread(trigger_outbound_call, to_number, twiml_url, account_sid, auth_token, from_number)
            return web.json_response(res)
        except urllib.error.HTTPError as e:
            return web.json_response({"ok": False, "error": f"Twilio HTTP {e.code}"}, status=502)

    app.router.add_get("/health", health)
    app.router.add_get("/twiml", twiml)
    app.router.add_post("/twiml", twiml)
    app.router.add_get("/ws/relay", ws_relay)
    app.router.add_post("/outbound", outbound)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="CallPilot Twilio ConversationRelay bridge")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--public-url", default=os.environ.get("PUBLIC_URL", ""))
    parser.add_argument("--language", default=os.environ.get("RELAY_LANGUAGE", "en-US"))
    parser.add_argument("--greeting", default=os.environ.get("RELAY_GREETING", DEFAULT_GREETING))
    parser.add_argument("--voice", default=os.environ.get("RELAY_VOICE", ""))
    args = parser.parse_args()
    app = create_app(
        public_url=args.public_url,
        greeting=args.greeting,
        language=args.language,
        voice=args.voice,
    )
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
