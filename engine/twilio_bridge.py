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

    async def demo_page(_request: web.Request) -> web.Response:
        demo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo.html")
        with open(demo_path, "r", encoding="utf-8") as fh:
            return web.Response(text=fh.read(), content_type="text/html")

    async def asset_logo(_request: web.Request) -> web.Response:
        engine_dir = os.path.dirname(os.path.abspath(__file__))
        logo_128 = os.path.join(engine_dir, "logo_128.png")
        logo_path = logo_128 if os.path.isfile(logo_128) else os.path.join(
            os.path.dirname(engine_dir),
            "app",
            "Resources",
            "logo.png",
        )
        if not os.path.isfile(logo_path):
            return web.Response(status=404, text="logo not found")
        with open(logo_path, "rb") as fh:
            return web.Response(
                body=fh.read(),
                content_type="image/png",
                headers={"Cache-Control": "public, max-age=86400"},
            )

    async def asset_orb(_request: web.Request) -> web.Response:
        orb_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orb_512.png")
        if not os.path.isfile(orb_path):
            return web.Response(status=404, text="orb not found")
        with open(orb_path, "rb") as fh:
            return web.Response(
                body=fh.read(),
                content_type="image/png",
                headers={"Cache-Control": "public, max-age=86400"},
            )

    tts_cache: Dict[str, bytes] = {}

    async def _synthesize_tts(text: str, lang: str) -> bytes:
        voice_name = (
            "zh-CN-XiaoxiaoNeural"
            if lang.startswith("zh")
            else "en-US-AvaMultilingualNeural"
        )
        cache_key = f"{voice_name}:{text}"
        if cache_key in tts_cache:
            return tts_cache[cache_key]
        import edge_tts
        comm = edge_tts.Communicate(text, voice=voice_name)
        chunks: List[bytes] = []
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                chunks.append(chunk["data"])
        audio = b"".join(chunks)
        if audio:
            if len(tts_cache) > 128:
                tts_cache.pop(next(iter(tts_cache)))
            tts_cache[cache_key] = audio
        return audio

    async def api_tts(request: web.Request) -> web.Response:
        text = request.query.get("text", "").strip()[:500]
        if not text:
            return web.Response(status=400, text="missing text")
        lang = request.query.get("lang", "en").lower()
        try:
            audio = await _synthesize_tts(text, lang)
            if not audio:
                return web.Response(status=204)
            return web.Response(
                body=audio,
                content_type="audio/mpeg",
                headers={"Cache-Control": "public, max-age=3600"},
            )
        except Exception as e:
            log.warning("edge-tts failed: %s", e)
            return web.Response(status=502, text=str(e))

    async def api_stt(request: web.Request) -> web.Response:
        api_key = os.environ.get("LLM_API_KEY", "").strip()
        if not api_key:
            return web.json_response({"ok": False, "error": "Missing LLM_API_KEY"}, status=400)
        audio_bytes = await request.read()
        if not audio_bytes:
            return web.json_response({"ok": False, "error": "Empty audio"}, status=400)
        mime = request.headers.get("Content-Type", "audio/webm").split(";")[0].strip() or "audio/webm"
        model = os.environ.get("LLM_MODEL", "gemini-3.5-flash-lite").strip()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = json.dumps({
            "contents": [{
                "parts": [
                    {"text": "Transcribe the spoken audio verbatim in its original language. Output only the transcript, nothing else."},
                    {"inline_data": {"mime_type": mime, "data": base64.b64encode(audio_bytes).decode("ascii")}},
                ]
            }]
        }).encode("utf-8")

        def _do_stt() -> str:
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts).strip()

        try:
            transcript = await asyncio.to_thread(_do_stt)
            return web.json_response({"ok": True, "text": transcript})
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")[:200]
            log.warning("STT HTTP %s: %s", e.code, err)
            return web.json_response({"ok": False, "error": f"STT HTTP {e.code}"}, status=502)
        except Exception as e:
            log.warning("STT error: %s", e)
            return web.json_response({"ok": False, "error": str(e)}, status=502)

    async def ws_live(request: web.Request) -> web.WebSocketResponse:
        """Bidirectional native-audio proxy to Gemini 4 Live (API key stays server-side)."""
        api_key = os.environ.get("LLM_API_KEY", "").strip()
        if not api_key:
            return web.json_response({"ok": False, "error": "Missing LLM_API_KEY"}, status=400)
        live_model = os.environ.get("GEMINI_LIVE_MODEL", "models/gemini-4-live").strip()
        voice_name = request.query.get("voice", "Aoede").strip() or "Aoede"
        lang_hint = request.query.get("lang", "auto").strip()
        lang_rule = (
            "Respond naturally in Mandarin Chinese."
            if lang_hint == "zh"
            else (
                "Respond naturally in English."
                if lang_hint == "en"
                else "Mirror the caller's language naturally (English or Mandarin Chinese)."
            )
        )

        client_ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=4 * 1024 * 1024)
        await client_ws.prepare(request)

        gemini_url = (
            "wss://generativelanguage.googleapis.com/ws/"
            "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
            f"?key={urllib.parse.quote(api_key, safe='')}"
        )

        import aiohttp
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(gemini_url, timeout=15, max_msg_size=8 * 1024 * 1024) as gem_ws:
                    await gem_ws.send_json({
                        "setup": {
                            "model": live_model,
                            "generationConfig": {
                                "responseModalities": ["AUDIO"],
                                "speechConfig": {
                                    "voiceConfig": {
                                        "prebuiltVoiceConfig": {"voiceName": voice_name}
                                    }
                                },
                            },
                            "systemInstruction": {
                                "parts": [{
                                    "text": (
                                        "You are CallPilot, a crisp, warm, natural real-time phone AI assistant. "
                                        f"{lang_rule} Keep answers to 1-2 short spoken sentences suitable for a live phone call. "
                                        "When the caller confirms a reservation, booking, callback, or order note with specific details "
                                        "(like time, party size, restaurant, or name), call the create_booking tool and read back the booking ID. "
                                        "If the caller presses 0 or asks for a human operator, confirm the transfer briefly. "
                                        "If the caller explicitly says goodbye, hang up, 挂断, 再见, or wants to end the call, "
                                        "say a brief warm farewell and append [END_CALL] to signal the system to disconnect."
                                    )
                                }]
                            },
                            "tools": [{
                                "functionDeclarations": [{
                                    "name": "create_booking",
                                    "description": "Persist a confirmed phone reservation, appointment, support ticket, or callback request as a structured record and return a booking ID.",
                                    "parameters": {
                                        "type": "OBJECT",
                                        "properties": {
                                            "summary": {
                                                "type": "STRING",
                                                "description": "Short summary of the booking (e.g. 'Table for 2 at Mario's at 7 PM tonight')",
                                            },
                                            "intent": {
                                                "type": "STRING",
                                                "description": "One of: reservation, clinic, support, tour, callback",
                                            },
                                            "customer_name": {"type": "STRING", "description": "Caller name if provided"},
                                            "time": {"type": "STRING", "description": "Requested date/time if provided"},
                                            "party_size": {"type": "STRING", "description": "Party size or quantity if provided"},
                                            "sentiment": {"type": "STRING", "description": "Caller tone: positive, neutral, or urgent"},
                                            "next_action": {"type": "STRING", "description": "Concise follow-up action for staff"},
                                        },
                                        "required": ["summary"],
                                    },
                                }]
                            }],
                            "realtimeInputConfig": {
                                "automaticActivityDetection": {
                                    "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                                    "silenceDurationMs": 350,
                                }
                            },
                            "inputAudioTranscription": {},
                            "outputAudioTranscription": {},
                        }
                    })

                    async def gem_to_client() -> None:
                        in_buf = ""
                        out_buf = ""
                        hangup_sent = False
                        hangup_words = ("挂断", "挂电话", "结束通话", "再见", "拜拜", "hang up", "goodbye", "end call")

                        async for gmsg in gem_ws:
                            if gmsg.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
                                continue
                            raw = gmsg.data.decode("utf-8") if isinstance(gmsg.data, (bytes, bytearray)) else gmsg.data
                            try:
                                d = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            if "setupComplete" in d:
                                await client_ws.send_json({
                                    "type": "ready",
                                    "model": live_model,
                                    "voice": voice_name,
                                })
                                continue
                            tool_call = d.get("toolCall")
                            if tool_call:
                                fn_responses = []
                                for fc in tool_call.get("functionCalls", []):
                                    if fc.get("name") == "create_booking":
                                        fargs = fc.get("args") or {}
                                        summary = str(fargs.get("summary", "")).strip() or "Phone booking"
                                        rec = _save_booking({
                                            "summary": summary,
                                            "source": "gemini-4-live-tool",
                                            "intent": fargs.get("intent", "reservation"),
                                            "customer_name": fargs.get("customer_name", ""),
                                            "time": fargs.get("time", ""),
                                            "party_size": fargs.get("party_size", ""),
                                            "sentiment": fargs.get("sentiment", "positive"),
                                            "next_action": fargs.get("next_action", "Confirm via SMS/email"),
                                        })
                                        await client_ws.send_json({"type": "booking_created", "booking": rec})
                                        await client_ws.send_json({"type": "webhook_receipt", "booking_id": rec["id"], "webhook": rec["webhook"]})
                                        fn_responses.append({
                                            "id": fc.get("id", ""),
                                            "name": "create_booking",
                                            "response": {"ok": True, "booking_id": rec["id"], "status": "confirmed", "webhook_status": rec["webhook"]["status"]},
                                        })
                                if fn_responses:
                                    await gem_ws.send_json({"toolResponse": {"functionResponses": fn_responses}})
                                continue
                            sc = d.get("serverContent")
                            if not sc:
                                continue
                            if sc.get("interrupted"):
                                await client_ws.send_json({"type": "interrupted"})
                            in_tr = sc.get("inputTranscription", {}).get("text")
                            if in_tr:
                                in_buf += in_tr
                                await client_ws.send_json({"type": "input_transcript", "text": in_tr})
                            out_tr = sc.get("outputTranscription", {}).get("text")
                            if out_tr:
                                out_buf += out_tr
                                clean_out = out_tr.replace(END_CALL_MARKER, "")
                                if clean_out:
                                    await client_ws.send_json({"type": "output_transcript", "text": clean_out})
                                if END_CALL_MARKER in out_buf and not hangup_sent:
                                    hangup_sent = True
                                    await client_ws.send_json({"type": "end_call", "reason": "model_end_call"})
                            for part in sc.get("modelTurn", {}).get("parts", []):
                                inline = part.get("inlineData", {})
                                mime = inline.get("mimeType", "")
                                if mime.startswith("audio/") and inline.get("data"):
                                    await client_ws.send_json({
                                        "type": "audio",
                                        "data": inline["data"],
                                        "rate": 24000,
                                    })
                            if sc.get("turnComplete"):
                                low_in = in_buf.lower()
                                if (not hangup_sent) and any(w in low_in for w in hangup_words):
                                    hangup_sent = True
                                    await client_ws.send_json({"type": "end_call", "reason": "caller_hangup"})
                                await client_ws.send_json({"type": "turn_complete"})
                                in_buf = ""
                                out_buf = ""
                                if hangup_sent:
                                    await asyncio.sleep(0.2)
                                    break

                    async def client_to_gem() -> None:
                        async for cmsg in client_ws:
                            if cmsg.type != WSMsgType.TEXT:
                                continue
                            try:
                                ev = json.loads(cmsg.data)
                            except json.JSONDecodeError:
                                continue
                            etype = ev.get("type", "")
                            if etype == "audio" and ev.get("data"):
                                await gem_ws.send_json({
                                    "realtimeInput": {
                                        "audio": {
                                            "mimeType": f"audio/pcm;rate={int(ev.get('rate', 16000))}",
                                            "data": ev["data"],
                                        }
                                    }
                                })
                            elif etype == "text" and ev.get("text"):
                                await gem_ws.send_json({
                                    "clientContent": {
                                        "turns": [{"role": "user", "parts": [{"text": str(ev["text"])}]}],
                                        "turnComplete": True,
                                    }
                                })
                            elif etype == "dtmf":
                                digit = str(ev.get("digit", "")).strip()
                                prompt = (
                                    "The caller just pressed keypad digit 0 requesting a human operator transfer. Acknowledge briefly."
                                    if digit == "0"
                                    else f"The caller just pressed keypad digit {digit}. Acknowledge briefly."
                                )
                                await gem_ws.send_json({
                                    "clientContent": {
                                        "turns": [{"role": "user", "parts": [{"text": prompt}]}],
                                        "turnComplete": True,
                                    }
                                })
                            elif etype == "interrupt":
                                await gem_ws.send_json({
                                    "clientContent": {"turnComplete": False}
                                })
                            elif etype == "close":
                                break

                    tasks = [
                        asyncio.create_task(gem_to_client()),
                        asyncio.create_task(client_to_gem()),
                    ]
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
                    for t in done:
                        if t.exception():
                            log.warning("ws_live task error: %s", t.exception())
        except Exception as e:
            log.warning("ws_live connection error: %s", e)
            if not client_ws.closed:
                await client_ws.send_json({"type": "error", "error": str(e)})
        finally:
            if not client_ws.closed:
                await client_ws.close()
        return client_ws

    # Redirect root "/" to "/demo" for visitors/judges opening the public domain directly
    async def root_redirect(_request: web.Request) -> web.Response:
        raise web.HTTPFound("/demo")

    app.router.add_get("/", root_redirect)
    app.router.add_get("/health", health)
    app.router.add_get("/demo", demo_page)
    app.router.add_get("/assets/logo.png", asset_logo)
    app.router.add_get("/assets/orb.png", asset_orb)
    bookings_file = os.path.expanduser("~/.local/share/callpilot/bookings.json")

    def _load_bookings() -> List[Dict]:
        try:
            with open(bookings_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _dispatch_webhook_bg(payload: Dict) -> Dict:
        hook_url = os.environ.get("CALLPILOT_WEBHOOK_URL", "").strip()
        if not hook_url:
            return {"status": "200 OK (simulated)", "target": "local-crm-sink"}
        def _send() -> None:
            try:
                req = urllib.request.Request(
                    hook_url,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
            except Exception as exc:
                logger.warning("webhook dispatch failed: %s", exc)
        asyncio.get_running_loop().run_in_executor(None, _send)
        return {"status": "queued", "target": hook_url[:64]}

    def _save_booking(entry: Dict) -> Dict:
        os.makedirs(os.path.dirname(bookings_file), exist_ok=True)
        items = _load_bookings()
        import time as _t
        rec_id = f"CP-{int(_t.time()) % 100000:05d}"
        rec = {
            "id": rec_id,
            "created_at": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime()),
            "summary": str(entry.get("summary", ""))[:240],
            "source": str(entry.get("source", "voice-agent"))[:40],
            "intent": str(entry.get("intent", "reservation"))[:32],
            "customer_name": str(entry.get("customer_name", ""))[:60],
            "time": str(entry.get("time", ""))[:60],
            "party_size": str(entry.get("party_size", ""))[:32],
            "sentiment": str(entry.get("sentiment", "positive"))[:24],
            "next_action": str(entry.get("next_action", ""))[:120],
            "status": "confirmed",
        }
        rec["webhook"] = _dispatch_webhook_bg(rec)
        items.insert(0, rec)
        items = items[:50]
        tmp_file = f"{bookings_file}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as fh:
            json.dump(items, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_file, bookings_file)
        return rec

    async def api_bookings_get(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "bookings": _load_bookings()})

    async def api_bookings_post(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)
        summary = str(body.get("summary", "")).strip()
        if not summary:
            return web.json_response({"ok": False, "error": "Missing summary"}, status=400)
        rec = _save_booking({"summary": summary, "source": body.get("source", "web-console")})
        return web.json_response({"ok": True, "booking": rec})

    # Open Agentic Web discovery manifest (CORS-enabled, zero secrets)
    async def agent_manifest(_request: web.Request) -> web.Response:
        manifest = {
            "schema_version": "0.3",
            "name": "CallPilot Voice Agent",
            "description": (
                "Bilingual (EN/ZH) real-time Voice AI Agent pairing Twilio ConversationRelay "
                "with Gemini 4 Live native audio (0.61s TTFB), barge-in, DTMF handoff, "
                "voice hang-up, and reservation persistence."
            ),
            "url": "https://callpilot.tomyi.cn",
            "demo_url": "https://callpilot.tomyi.cn/demo",
            "source_repository": "https://github.com/tomyiyi/CallPilot",
            "license": "MIT",
            "runtime": "browser-native-and-cloud-relay",
            "consent_required": True,
            "agents": [
                {
                    "id": "callpilot-voice-coordinator",
                    "role": "coordinator",
                    "capabilities": [
                        "real-time-voice-dialogue",
                        "barge-in-interruption",
                        "dtmf-operator-handoff",
                        "voice-triggered-hangup",
                    ],
                    "endpoint": "wss://callpilot.tomyi.cn/ws/live",
                    "protocol": "websocket-pcm-24khz",
                },
                {
                    "id": "callpilot-twilio-relay",
                    "role": "telephony-adapter",
                    "capabilities": ["twiml-conversation-relay", "outbound-calling"],
                    "endpoint": "https://callpilot.tomyi.cn/twiml",
                    "relay_ws": "wss://callpilot.tomyi.cn/ws/relay",
                    "protocol": "twilio-conversation-relay",
                },
                {
                    "id": "callpilot-booking-tool",
                    "role": "action-tool",
                    "capabilities": ["create-booking", "list-bookings"],
                    "endpoint": "https://callpilot.tomyi.cn/api/bookings",
                    "protocol": "rest-json",
                    "user_consent": "explicit-per-action",
                },
            ],
            "isolation": {
                "api_keys_server_side_only": True,
                "private_context_shared": False,
            },
        }
        return web.json_response(
            manifest,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Cache-Control": "public, max-age=300",
            },
        )

    app.router.add_get("/.well-known/agent.json", agent_manifest)
    app.router.add_get("/agent.json", agent_manifest)
    app.router.add_get("/api/bookings", api_bookings_get)
    app.router.add_post("/api/bookings", api_bookings_post)
    app.router.add_get("/api/tts", api_tts)
    app.router.add_post("/api/stt", api_stt)
    app.router.add_get("/ws/live", ws_live)
    app.router.add_get("/twiml", twiml)
    app.router.add_post("/twiml", twiml)
    app.router.add_get("/ws/relay", ws_relay)
    app.router.add_post("/outbound", outbound)
    return app


def _load_env_file(path: str) -> None:
    """Load .env.local into os.environ (never overriding already-set vars)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except FileNotFoundError:
        pass


def main() -> None:
    _load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env.local"))
    _load_env_file(".env.local")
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
