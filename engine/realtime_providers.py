"""Offline-testable WebSocket adapters for realtime mono PCM16 voice sessions."""

from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import inspect
import io
import json
import struct
import sys
import uuid
import zlib
from abc import ABC, abstractmethod
from array import array
from collections import deque
from dataclasses import asdict, dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping, Protocol
from urllib.parse import urlencode

Frame = str | bytes
Event = dict[str, Any]
Handler = Callable[..., Mapping | Awaitable[Mapping]]
RATES = (16000, 24000)


class WebSocketTransport(Protocol):
    """One complete WebSocket message per send/recv. None means clean EOF."""

    async def connect(self, url: str, headers: dict[str, str]) -> None: ...
    async def send(self, frame: Frame) -> None: ...
    async def recv(self) -> Frame | None: ...
    async def close(self) -> None: ...


class MemoryTransport:
    """Scripted offline socket. Credentials are deliberately not recorded."""

    def __init__(self, incoming: Iterable[Frame] = ()):
        self.incoming = deque(incoming)
        self.sent: list[Frame] = []
        self.closed = True

    async def connect(self, url, headers):
        self.closed = False

    async def send(self, frame):
        if self.closed:
            raise ConnectionError("transport closed")
        self.sent.append(frame)

    async def recv(self):
        return self.incoming.popleft() if self.incoming and not self.closed else None

    async def close(self):
        self.closed = True


class PCM16Resampler:
    """Linear interpolation with an integer clock and one retained source sample."""

    def __init__(self, input_rate: int, output_rate: int, *, allow_partial: bool = False):
        if any(type(rate) is not int or rate not in RATES for rate in (input_rate, output_rate)):
            raise ValueError("PCM rates must be 16000 or 24000 Hz")
        self.input_rate = input_rate
        self.output_rate = output_rate
        self._allow_partial = allow_partial
        self.reset()

    def reset(self):
        self._read = self._written = 0
        self._last = 0
        self._partial = b""

    def process(self, pcm: bytes) -> bytes:
        if not isinstance(pcm, (bytes, bytearray, memoryview)):
            raise TypeError("expected PCM bytes")
        pcm = self._partial + bytes(pcm)
        if len(pcm) % 2:
            if not self._allow_partial:
                raise ValueError("PCM16 requires whole two-byte samples")
            pcm, self._partial = pcm[:-1], pcm[-1:]
        else:
            self._partial = b""
        if not pcm or self.input_rate == self.output_rate:
            return pcm

        # One source sample spans 'width' ticks. Each output advances 'step'.
        width, step = self.output_rate, self.input_rate
        samples = array("h")
        samples.frombytes(pcm)
        if sys.byteorder == "big":
            samples.byteswap()
        result = array("h")
        pos = self._written * step - self._read * width
        # pos can be negative when the interpolation crosses a chunk boundary.
        while pos <= (len(samples) - 1) * width:
            i, remainder = divmod(pos, width)
            left = samples[i] if i >= 0 else self._last
            if remainder:
                value = left * (width - remainder) + samples[i + 1] * remainder
                left = (value + width // 2) // width
            result.append(left)
            pos += step
        self._last = samples[-1]
        self._read += len(samples)
        self._written += len(result)
        if sys.byteorder == "big":
            result.byteswap()
        return result.tobytes()

    def flush(self) -> bytes:
        """Hold the endpoint to the nearest output count (ties up), then reset."""
        if self._partial:
            raise ValueError("incomplete PCM16 sample at end of input")
        target = (self._read * self.output_rate + self.input_rate // 2) // self.input_rate
        tail = struct.pack("<h", self._last) * (target - self._written)
        self.reset()
        return tail


def resample_pcm16(pcm: bytes, input_rate: int, output_rate: int) -> bytes:
    converter = PCM16Resampler(input_rate, output_rate)
    return converter.process(pcm) + converter.flush()


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _error(message, code="protocol_error") -> Event:
    return {"type": "error", "code": str(code), "message": str(message)}


def _text(text, role="assistant") -> Event:
    if not isinstance(text, str):
        raise ValueError("invalid transcript")
    return {"type": "transcript_delta", "role": role, "text": text}


@dataclass(frozen=True)
class ProtocolSpec:
    provider: str
    endpoint: str
    model: str | None
    voice: str
    languages: tuple[str, ...]
    input_rate: int
    cn_direct: bool
    auth_headers: tuple[str, ...]
    output_rate: int = 24000
    tool_mode: str = "function_call"

    @property
    def capabilities(self) -> dict[str, bool | int]:
        """CallPilot badges for the CN routing profile and native microphone rate."""
        return {
            "supports_cantonese": "yue-HK" in self.languages,
            "requires_proxy": not self.cn_direct,
            "native_barge_in": True,  # All four profiles send a provider interruption.
            "sample_rate_hz": self.input_rate,
        }


PROTOCOLS = {p.provider: p for p in (
    ProtocolSpec("qwen_omni", "wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
                 "qwen3-omni-flash-realtime", "Cherry", ("zh-CN", "yue-HK", "en"),
                 16000, True, ("Authorization",)),
    ProtocolSpec("doubao_realtime", "wss://openspeech.bytedance.com/api/v3/realtime/dialogue",
                 None, "zh_female_vv_jupiter_bigtts", ("zh-CN",), 16000, True,
                 ("X-Api-App-ID", "X-Api-Access-Key", "X-Api-App-Key"),
                 tool_mode="chat_json"),
    ProtocolSpec("openai_realtime", "wss://api.openai.com/v1/realtime",
                 "gpt-realtime", "marin", ("zh-CN", "en"), 24000, False, ("Authorization",)),
    ProtocolSpec("gemini_live",
                 "wss://generativelanguage.googleapis.com/ws/"
                 "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
                 "gemini-2.5-flash-native-audio-preview-12-2025", "Aoede",
                 ("zh-CN", "en"), 16000, False, ("x-goog-api-key",)),
)}

_LANGUAGES = {
    "zh": "zh-CN", "zh-cn": "zh-CN", "mandarin": "zh-CN",
    "yue": "yue-HK", "yue-hk": "yue-HK", "zh-hk": "yue-HK", "cantonese": "yue-HK",
    "en": "en", "en-us": "en", "en-gb": "en", "english": "en",
}
_PROMPTS = {"zh-CN": "请用普通话交流。", "yue-HK": "請用廣東話（粵語）交流。",
            "en": "Speak English."}


def _declarations(gemini=False):
    string, integer, obj = ("STRING", "INTEGER", "OBJECT") if gemini else ("string", "integer", "object")
    return [
        {"name": "end_call", "description": "End this call after confirmation.",
         "parameters": {"type": obj, "properties": {"reason": {"type": string}}}},
        {"name": "create_booking", "description": "Create a confirmed table reservation.",
         "parameters": {"type": obj, "properties": {
             "date": {"type": string, "description": "Local date YYYY-MM-DD"},
             "time": {"type": string, "description": "Local time HH:MM"},
             "party_size": {"type": integer}},
             "required": ["date", "time", "party_size"]}},
    ]


def _valid_arguments(name: str, args: dict) -> bool:
    if name == "end_call":
        return args.keys() <= {"reason"} and isinstance(args.get("reason", ""), str)
    return (name == "create_booking" and args.keys() == {"date", "time", "party_size"}
            and all(isinstance(args[k], str) and args[k].strip() for k in ("date", "time"))
            and type(args["party_size"]) is int and args["party_size"] > 0)


# Volcengine v1 uses network byte order for lengths, event numbers and codes.
# The PCM samples in the payload are little-endian.
_CONNECTION_EVENTS = {1, 2, 50, 51, 52}
_MAX_PAYLOAD = 8 * 1024 * 1024


def encode_doubao_frame(event: int, payload: dict | bytes, session_id: str = "",
                        *, server=False, compress=True) -> bytes:
    """Build an event-bearing v1 request or scripted server response."""
    audio = isinstance(payload, bytes)
    kind = (0xB if audio else 0x9) if server else (0x2 if audio else 0x1)
    raw = payload if audio else _json(_object(payload)).encode()
    if compress:
        raw = gzip.compress(raw, mtime=0)
    header = bytes([0x11, kind << 4 | 4, (0 if audio else 0x10) | int(compress), 0])
    body = struct.pack(">I", event)
    if event not in (1, 2):
        if not session_id and event not in _CONNECTION_EVENTS:
            raise ValueError("missing Doubao session ID")
        sid = session_id.encode()
        body += struct.pack(">I", len(sid)) + sid
    return header + body + struct.pack(">I", len(raw)) + raw


def decode_doubao_frame(frame: bytes) -> dict:
    """Decode v1 full, audio and error messages, checking all length prefixes."""
    if not isinstance(frame, bytes) or len(frame) < 4 or frame[0] >> 4 != 1:
        raise ValueError("invalid Doubao header")
    offset = (frame[0] & 15) * 4
    kind, flags = frame[1] >> 4, frame[1] & 15
    codec, compression = frame[2] >> 4, frame[2] & 15
    if (offset < 4 or kind not in (1, 2, 9, 11, 15) or flags & 8
            or codec not in (0, 1) or compression not in (0, 1)):
        raise ValueError("unsupported Doubao header")

    def take(size):
        nonlocal offset
        if offset + size > len(frame):
            raise ValueError("truncated Doubao frame")
        data = frame[offset:offset + size]
        offset += size
        return data

    def number():
        return int.from_bytes(take(4), "big")

    result = {"kind": kind, "event": None, "gzip": bool(compression)}
    if kind == 15:
        result["code"] = number()
    else:
        if flags & 1:
            result["sequence"] = int.from_bytes(take(4), "big", signed=True)
        if flags & 4:
            event = result["event"] = number()
            if event not in (1, 2):
                key = "connect_id" if event in _CONNECTION_EVENTS else "session_id"
                result[key] = take(number()).decode()
    data = take(number())
    if offset != len(frame):
        raise ValueError("unexpected trailing Doubao bytes")
    if compression:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(_MAX_PAYLOAD + 1)
    if len(data) > _MAX_PAYLOAD:
        raise ValueError("Doubao payload too large")
    if codec and kind not in (2, 11):
        data = json.loads(data) if data else {}
    result["payload"] = data
    return result


class RealtimeVoiceAdapter(ABC):
    """One voice session. Use one reader and await writes from any asyncio task."""

    provider: str

    def __init__(self, transport: WebSocketTransport | None = None, *,
                 language="zh-CN", model=None, voice=None, instructions="",
                 input_rate=16000, output_rate=24000, session_id=None):
        self.spec = PROTOCOLS[self.provider]
        self.transport = transport
        self.language = _LANGUAGES.get(language.lower().replace("_", "-"))
        if self.language not in self.spec.languages:
            raise ValueError(f"unsupported language for {self.provider}: {language}")
        self.instructions = (_PROMPTS[self.language] + " " + instructions).strip()
        self.model = model or self.spec.model
        self.voice = voice or self.spec.voice
        self.url = self.spec.endpoint
        self._headers: dict[str, str] = {}
        self.session_id = session_id or str(uuid.uuid4())
        self._input = PCM16Resampler(input_rate, self.spec.input_rate, allow_partial=True)
        self._output = PCM16Resampler(self.spec.output_rate, output_rate)
        self._queue: deque[Event] = deque()
        self._pending: dict[str, tuple[str, dict]] = {}
        self._seen: set[str] = set()
        self._dispatching: set[str] = set()
        self._lock = asyncio.Lock()
        self._state = "new"
        self._responding = self._muted = False

    @property
    def input_rate(self) -> int:
        return self._input.input_rate

    @property
    def output_rate(self) -> int:
        return self._output.output_rate

    @abstractmethod
    def handshake_frames(self) -> list[Frame]:
        """Ordered setup requests. Each waits for its provider acknowledgement."""

    @abstractmethod
    def _decode(self, frame: Frame) -> dict: ...

    @abstractmethod
    def _ack(self, message: dict, index: int) -> bool: ...

    @abstractmethod
    def _audio_frames(self, data: bytes) -> list[Frame]: ...

    @abstractmethod
    def cancel_frame(self) -> Frame:
        """Build a provider interruption request without changing session state."""

    @abstractmethod
    def _tool_frames(self, call_id: str, name: str, result: dict) -> list[Frame]: ...

    @abstractmethod
    def _parse(self, message: dict) -> list[Event]: ...

    def _end_input_frames(self) -> list[Frame]:
        return []

    def _finish_frames(self) -> list[Frame]:
        return []

    def handshake_preview(self) -> dict:
        frames = [self._decode(f) for f in self.handshake_frames()]
        return {"provider": self.provider, "language": self.language, "url": self.url,
                "headers": self._headers.copy(), "auth_headers": list(self.spec.auth_headers),
                "frames": frames}

    async def connect(self, headers: Mapping[str, str] | None = None, *, timeout=10.0):
        if self.transport is None:
            raise ValueError("a WebSocket transport is required")
        if self._state != "new":
            raise RuntimeError("create a new adapter for each session")
        self._state = "connecting"

        async def start():
            await self.transport.connect(self.url, {**self._headers, **(headers or {})})
            for index, request in enumerate(self.handshake_frames()):
                await self.transport.send(request)
                while True:
                    raw = await self.transport.recv()
                    if raw is None:
                        raise ConnectionError("EOF during handshake")
                    message = self._decode(raw)
                    if self._ack(message, index):
                        break
                    for event in self._parse(message):
                        if event["type"] == "error":
                            raise ConnectionError(event["message"])
                        self._queue.append(event)

        try:
            await asyncio.wait_for(start(), timeout)
        except BaseException:
            self._state = "closed"
            await self.transport.close()
            raise
        self._state = "ready"
        return self

    def _ready(self):
        if self._state != "ready":
            raise RuntimeError("session is not connected")

    async def _send(self, frames: Iterable[Frame]):
        for frame in frames:
            await self.transport.send(frame)

    async def send_audio(self, pcm: bytes):
        """Accept arbitrary microphone byte boundaries, retaining a split sample."""
        async with self._lock:
            self._ready()
            data = self._input.process(pcm)
            if data:
                await self._send(self._audio_frames(data))

    async def end_input(self):
        """Drain microphone resampling and signal the end of manual activity."""
        async with self._lock:
            self._ready()
            data = self._input.flush()
            if data:
                await self._send(self._audio_frames(data))
            await self._send(self._end_input_frames())

    def _interrupt(self):
        self._output.reset()
        self._queue = deque(e for e in self._queue if e["type"] != "audio_delta")
        self._muted = self._responding

    async def barge_in(self):
        async with self._lock:
            self._ready()
            self._interrupt()
            await self._send([self.cancel_frame()])

    def _audio(self, data: bytes) -> list[Event]:
        if self._muted:
            return []
        self._responding = True
        return self._pcm_event(self._output.process(data))

    def _pcm_event(self, data: bytes) -> list[Event]:
        if not data:
            return []
        return [{"type": "audio_delta", "audio": data, "sample_rate": self.output_rate}]

    def _complete(self, interrupted=False) -> list[Event]:
        interrupted = interrupted or self._muted
        tail = self._output.flush()
        self._responding = self._muted = False
        return ([] if interrupted else self._pcm_event(tail)) + [
            {"type": "turn_complete", "interrupted": interrupted}]

    def _call(self, call_id, name, args) -> list[Event]:
        if self._muted or (isinstance(call_id, str) and call_id in self._seen):
            return []
        if not all(isinstance(s, str) and s for s in (call_id, name)):
            return [_error("missing tool name or call ID")]
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return [_error("invalid tool argument JSON")]
        if not isinstance(args, dict):
            return [_error("tool arguments must be an object")]
        self._seen.add(call_id)
        self._pending[call_id] = (name, args.copy())
        return [{"type": "tool_call", "name": name, "call_id": call_id, "arguments": args}]

    async def send_tool_result(self, call_id: str, result: Mapping):
        """Reply once to a pending call, including results obtained outside Python."""
        async with self._lock:
            self._ready()
            if call_id in self._dispatching:
                raise ValueError("tool already running")
            await self._reply(call_id, result)

    async def _reply(self, call_id, result):
        if call_id not in self._pending:
            raise ValueError("unknown, cancelled or already answered call")
        name, _ = self._pending[call_id]
        frames = self._tool_frames(call_id, name, dict(result))
        del self._pending[call_id]
        await self._send(frames)

    async def dispatch_tool(self, call_id: str, handlers: Mapping[str, Handler]) -> dict:
        """Run an explicitly approved sync/async handler once and send its result."""
        self._ready()
        if call_id not in self._pending or call_id in self._dispatching:
            raise ValueError("tool call is not pending")
        name, args = self._pending[call_id]
        self._dispatching.add(call_id)
        try:
            if name not in ("end_call", "create_booking"):
                result = {"error": "unknown tool", "code": "unknown_tool"}
            elif not _valid_arguments(name, args):
                result = {"error": "invalid arguments"}
            elif name not in handlers:
                result = {"error": "tool unavailable"}
            else:
                try:
                    value = handlers[name](**args)
                    if inspect.isawaitable(value):
                        value = await value
                    result = dict(value)
                    _json(result)
                except Exception:
                    result = {"error": "tool handler failed"}
            async with self._lock:
                self._ready()
                await self._reply(call_id, result)
            return result
        finally:
            self._dispatching.discard(call_id)

    def parse_frame(self, frame: Frame) -> list[Event]:
        """Normalize one message. Unknown extensions are ignored."""
        try:
            return self._parse(self._decode(frame))
        except (ValueError, TypeError, KeyError, AttributeError, IndexError,
                EOFError, gzip.BadGzipFile, zlib.error, RecursionError) as exc:
            return [_error(f"Malformed {self.provider} message ({type(exc).__name__})")]

    async def recv(self) -> Event | None:
        if self._state == "eof":
            return None
        self._ready()
        while not self._queue:
            frame = await self.transport.recv()
            if frame is None:
                self._state = "eof"
                return None
            events = self.parse_frame(frame)
            self._queue.extend(events)
        return self._queue.popleft()

    async def __aiter__(self) -> AsyncIterator[Event]:
        while (event := await self.recv()) is not None:
            yield event

    async def close(self):
        async with self._lock:
            if self._state == "closed":
                return
            ready = self._state == "ready"
            self._state = "closed"
            self._pending.clear()
            self._queue.clear()
            if self.transport is not None:
                try:
                    if ready:
                        await self._send(self._finish_frames())
                finally:
                    await self.transport.close()


class _JsonAdapter(RealtimeVoiceAdapter):
    def _decode(self, frame):
        return _object(json.loads(frame))


class _RealtimeJSON(_JsonAdapter):
    """Event grammar shared by DashScope Omni and the OpenAI Realtime API."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.url += "?" + urlencode({"model": self.model})
        self._arguments: dict[str, str] = {}
        self._calls: dict[str, tuple[str, str]] = {}
        self._staged: list[dict] = []
        self._input_text: dict[str, str] = {}
        self._response_id = None

    @abstractmethod
    def _session(self) -> dict: ...

    def _client_event(self, kind, **fields):
        return _json({"type": kind, **fields})

    def handshake_frames(self):
        session = self._session()
        session.update(instructions=self.instructions, tool_choice="auto",
                       tools=[dict(type="function", **item) for item in _declarations()])
        return [self._client_event("session.update", session=session)]

    def _ack(self, message, index):
        return message.get("type") == "session.updated"

    def _audio_frames(self, data):
        return [self._client_event("input_audio_buffer.append", audio=_b64(data))]

    def cancel_frame(self):
        return self._client_event("response.cancel")

    def _tool_frames(self, call_id, name, result):
        item = {"type": "function_call_output", "call_id": call_id, "output": _json(result)}
        frames = [self._client_event("conversation.item.create", item=item)]
        if len(self._pending) == 1:  # Resume only once, after the last tool result.
            frames.append(self._client_event("response.create"))
        return frames

    def _function(self, item):
        if self._response_id is not None:
            # An immediate tool reply would race the still-active response.
            self._staged.append(item)
            return []
        key = item.get("item_id") or item.get("id") or item.get("call_id")
        previous_id, previous_name = self._calls.get(key, (None, None))
        call_id, name = item.get("call_id", previous_id), item.get("name", previous_name)
        args = item.get("arguments") or self._arguments.get(key, "{}")
        return self._call(call_id, name, args)

    def _parse(self, message):
        kind = message.get("type", "")
        if kind == "error":
            err = message.get("error", message)
            if isinstance(err, dict):
                return [_error(err.get("message", "Realtime error"), err.get("code", "error"))]
            return [_error(err)]
        if kind == "response.created":
            self._response_id = message.get("response", {}).get("id", "")
            self._arguments.clear()
            self._calls.clear()
            self._staged.clear()
            self._responding, self._muted = True, False
            self._output.reset()
            return []
        if kind == "input_audio_buffer.speech_started":
            self._interrupt()
            return []
        if kind.startswith("conversation.item.input_audio_transcription."):
            key = message.get("item_id", "")
            if kind.endswith(".delta"):
                delta = message["delta"]
                self._input_text[key] = self._input_text.get(key, "") + delta
                return [_text(delta, "user")]
            if kind.endswith(".completed"):
                text = message["transcript"].removeprefix(self._input_text.pop(key, ""))
                return [_text(text, "user")] if text else []
            if kind.endswith(".failed"):
                return [_error(message.get("error", "transcription failed"), "transcription")]
        if kind == "response.done":
            response = message.get("response", {})
            if self._response_id and response.get("id", self._response_id) != self._response_id:
                return []
            status = response.get("status", "completed")
            events = []
            self._response_id = None
            staged, self._staged = self._staged, []
            if status == "completed":
                for item in response.get("output", []):
                    if item.get("type") == "function_call":
                        events.extend(self._function(item))
                for item in staged:
                    events.extend(self._function(item))
            elif status == "failed":
                detail = response.get("status_details") or {}
                err = detail.get("error", {})
                events.append(_error(err.get("message", "response failed"), err.get("code", status)))
            self._arguments.clear()
            self._calls.clear()
            return events + self._complete(status in ("cancelled", "canceled", "failed"))
        if self._muted or (self._response_id and message.get("response_id", self._response_id)
                           != self._response_id):
            return []
        if kind in ("response.audio.delta", "response.output_audio.delta"):
            return self._audio(base64.b64decode(message["delta"], validate=True))
        if kind in ("response.audio_transcript.delta", "response.output_audio_transcript.delta",
                    "response.text.delta", "response.output_text.delta"):
            self._responding = True
            return [_text(message["delta"])]
        if kind in ("response.output_item.added", "response.output_item.done"):
            item = message["item"]
            if item.get("type") == "function_call":
                key = item.get("id") or item["call_id"]
                self._calls[key] = (item["call_id"], item["name"])
                if kind.endswith(".done"):
                    return self._function(item)
        if kind == "response.function_call_arguments.delta":
            key = message.get("item_id") or message["call_id"]
            self._arguments[key] = self._arguments.get(key, "") + message["delta"]
        if kind == "response.function_call_arguments.done":
            return self._function(message)
        return []


class QwenOmniAdapter(_RealtimeJSON):
    provider = "qwen_omni"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._event_id = 0

    def _client_event(self, kind, **fields):
        # A session has one update. Repeated previews keep the same setup ID.
        if kind == "session.update":
            event_id = "event_0"
        else:
            self._event_id += 1
            event_id = f"event_{self._event_id}"
        return super()._client_event(kind, event_id=event_id, **fields)

    def _session(self):
        return {"modalities": ["text", "audio"], "voice": self.voice,
                "input_audio_format": "pcm", "output_audio_format": "pcm",
                "input_audio_transcription": {"model": "gummy-realtime-v1"},
                "turn_detection": {"type": "server_vad", "silence_duration_ms": 500}}


class OpenAIRealtimeAdapter(_RealtimeJSON):
    provider = "openai_realtime"

    def _session(self):
        pcm = {"type": "audio/pcm", "rate": 24000}
        return {"type": "realtime", "output_modalities": ["audio"],
                "audio": {"input": {"format": pcm,
                                    "transcription": {"model": "gpt-4o-mini-transcribe"},
                                    "turn_detection": {"type": "server_vad"}},
                          "output": {"format": pcm, "voice": self.voice}}}


class GeminiLiveAdapter(_JsonAdapter):
    provider = "gemini_live"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._activity = False

    def handshake_frames(self):
        setup = {
            "model": "models/" + self.model.removeprefix("models/"),
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice}}},
            },
            "systemInstruction": {"parts": [{"text": self.instructions}]},
            "realtimeInputConfig": {"automaticActivityDetection": {"disabled": True},
                                    "activityHandling": "START_OF_ACTIVITY_INTERRUPTS"},
            "inputAudioTranscription": {}, "outputAudioTranscription": {},
            "tools": [{"functionDeclarations": _declarations(gemini=True)}],
        }
        return [_json({"setup": setup})]

    def _ack(self, message, index):
        return "setupComplete" in message

    def cancel_frame(self):
        return _json({"realtimeInput": {"activityStart": {}}})

    def _audio_frames(self, data):
        frames = [] if self._activity else [self.cancel_frame()]
        self._activity = True
        audio = {"data": _b64(data), "mimeType": "audio/pcm;rate=16000"}
        return frames + [_json({"realtimeInput": {"audio": audio}})]

    def _end_input_frames(self):
        if not self._activity:
            return []
        self._activity = False
        return [_json({"realtimeInput": {"activityEnd": {}}})]

    async def barge_in(self):
        async with self._lock:
            self._ready()
            self._interrupt()
            if not self._activity:
                await self._send([self.cancel_frame()])
                self._activity = True

    def _tool_frames(self, call_id, name, result):
        response = {"id": call_id, "name": name, "response": result}
        return [_json({"toolResponse": {"functionResponses": [response]}})]

    def _parse(self, message):
        if "error" in message:
            err = message["error"]
            return [_error(err.get("message", "Gemini error"), err.get("code", "error"))]
        for call_id in message.get("toolCallCancellation", {}).get("ids", []):
            self._pending.pop(call_id, None)
            self._seen.add(call_id)
            self._queue = deque(e for e in self._queue if e.get("call_id") != call_id)
        events = []
        content = message.get("serverContent", {})
        if content.get("interrupted"):
            self._interrupt()
            self._muted = True
        if "inputTranscription" in content:
            events.append(_text(content["inputTranscription"]["text"], "user"))
        if not self._muted:
            for part in content.get("modelTurn", {}).get("parts", []):
                if part.get("thought"):
                    continue
                if "inlineData" in part:
                    data = part["inlineData"]
                    mime = data.get("mimeType", "")
                    if mime.split(";")[0] != "audio/pcm":
                        continue
                    if "rate=" in mime and "rate=24000" not in mime.split(";"):
                        raise ValueError("unexpected Gemini audio rate")
                    events.extend(self._audio(base64.b64decode(data["data"], validate=True)))
                if "text" in part:
                    self._responding = True
                    events.append(_text(part["text"]))
            if "outputTranscription" in content:
                self._responding = True
                events.append(_text(content["outputTranscription"]["text"]))
            for call in message.get("toolCall", {}).get("functionCalls", []):
                events.extend(self._call(call["id"], call["name"], call.get("args", {})))
        if content.get("turnComplete"):
            events.extend(self._complete())
        return events


class DoubaoRealtimeAdapter(RealtimeVoiceAdapter):
    provider = "doubao_realtime"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._headers = {"X-Api-Resource-Id": "volc.speech.dialog",
                         "X-Api-Connect-Id": self.session_id}
        self._chat = ""
        self._plain = False
        self._asr = ""

    def _frame(self, event, data):
        return encode_doubao_frame(event, data, self.session_id)

    def handshake_frames(self):
        # The dialogue chat bridge is deliberately separate from native tool APIs.
        bridge = (' 需要调用工具时，只输出单个 JSON 对象，格式为 '
                  '{"tool_call":{"id":"唯一编号","name":"工具名","arguments":{}}}。'
                  '工具结果以 tool_result 返回。可用工具：' + _json(_declarations()))
        dialog = {"bot_name": "助手", "system_role": self.instructions + bridge,
                  "extra": {"input_mod": "audio"}}
        if self.model:
            dialog["extra"]["model"] = self.model
        config = {"asr": {"extra": {"end_smooth_window_ms": 500}},
                  "tts": {"speaker": self.voice,
                          "audio_config": {"channel": 1, "format": "pcm_s16le", "sample_rate": 24000}},
                  "dialog": dialog}
        return [self._frame(1, {}), self._frame(100, config)]

    def _decode(self, frame):
        message = decode_doubao_frame(frame)
        if message.get("session_id", self.session_id) != self.session_id:
            raise ValueError("unexpected Doubao session ID")
        return message

    def _ack(self, message, index):
        return message["kind"] == 9 and message["event"] == (50, 150)[index]

    def _audio_frames(self, data):
        return [self._frame(200, data)]

    def cancel_frame(self):
        return self._frame(515, {})

    def _finish_frames(self):
        return [self._frame(102, {}), self._frame(2, {})]

    def _tool_frames(self, call_id, name, result):
        reply = {"tool_result": {"id": call_id, "name": name, "result": result}}
        return [self._frame(501, {"content": _json(reply)})]

    def _finish_chat(self):
        text, self._chat, self._plain = self._chat, "", False
        if not text or self._muted:
            return []
        try:
            obj = json.loads(text)
        except ValueError:
            return [_text(text)]
        if isinstance(obj, dict) and set(obj) == {"tool_call"}:
            call = _object(obj["tool_call"])
            return self._call(call["id"], call["name"], call["arguments"])
        return [_text(text)]

    def _parse(self, message):
        event, data = message["event"], message["payload"]
        if message["kind"] == 15 or event in (51, 153, 599):
            code = message.get("code", event)
            if isinstance(data, bytes):
                data = data.decode(errors="replace")
            if isinstance(data, dict):
                code = data.get("code", code)
                data = data.get("message", data.get("error", data))
            return [_error(data, code)]
        if event == 450:  # ASRInfo, speech detected by the server
            self._interrupt()
            self._chat, self._asr, self._plain = "", "", False
        if event == 451:  # ASR results are cumulative hypotheses
            events = []
            for result in data.get("results", []):
                text = result["text"]
                if not result.get("is_interim", False):
                    delta = text.removeprefix(self._asr)
                    if delta:
                        events.append(_text(delta, "user"))
                    self._asr = text
            return events
        if event == 459:
            self._asr = ""
        if event == 350:
            self._responding, self._muted = True, False
        if event == 352 and message["kind"] == 11:
            return self._audio(data)
        if event == 550 and not self._muted:
            self._responding = True
            text = data["content"]
            if self._plain:
                return [_text(text)]
            self._chat += text
            # Buffer a possible tool envelope until ChatEnded. Stream ordinary text.
            if self._chat.strip() and not self._chat.lstrip().startswith("{"):
                self._plain = True
                text, self._chat = self._chat, ""
                return [_text(text)]
        if event == 559:
            return self._finish_chat()
        if event == 359:  # TTSEnd follows ChatEnded in audio sessions
            return self._finish_chat() + self._complete()
        return []


_ADAPTERS = {cls.provider: cls for cls in (
    QwenOmniAdapter, DoubaoRealtimeAdapter, OpenAIRealtimeAdapter, GeminiLiveAdapter,
)}


def create_adapter(provider: str, transport: WebSocketTransport | None = None,
                   **options) -> RealtimeVoiceAdapter:
    try:
        adapter = _ADAPTERS[provider]
    except KeyError:
        raise ValueError(f"unknown provider: {provider}") from None
    return adapter(transport, **options)


def list_protocols() -> list[dict]:
    return [dict(asdict(spec), capabilities=spec.capabilities) for spec in PROTOCOLS.values()]


_DEMO_ID = "00000000-0000-4000-8000-000000000001"


def _script(adapter: RealtimeVoiceAdapter) -> Iterable[Frame]:
    """One interrupted reply followed by a booking and a closing turn."""
    pcm = struct.pack("<6h", 0, 600, 1200, 600, 0, -600)
    text = {"zh-CN": "已确认", "yue-HK": "確認咗", "en": "Confirmed"}[adapter.language]
    calls = [("demo-1", "create_booking", {"date": "2030-06-01", "time": "18:30", "party_size": 2}),
             ("demo-2", "end_call", {"reason": "done"})]
    if adapter.provider == "doubao_realtime":
        def server(event, payload):
            return encode_doubao_frame(event, payload, adapter.session_id, server=True)
        yield server(50, {})
        yield server(150, {})
        yield server(352, pcm)
        yield server(359, {})
        for cid, name, args in calls:
            call = {"id": cid, "name": name, "arguments": args}
            yield server(550, {"content": _json({"tool_call": call})})
            yield server(559, {})
            yield server(359, {})
        yield server(550, {"content": text})
        yield server(352, pcm)
        yield server(359, {})
    elif adapter.provider == "gemini_live":
        audio = {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": _b64(pcm)}}
        yield _json({"setupComplete": {}})
        yield _json({"serverContent": {"modelTurn": {"parts": [audio]}}})
        yield _json({"serverContent": {"interrupted": True, "turnComplete": True}})
        for cid, name, args in calls:
            call = {"id": cid, "name": name, "args": args}
            yield _json({"toolCall": {"functionCalls": [call]}})
        yield _json({"serverContent": {"outputTranscription": {"text": text},
                                       "modelTurn": {"parts": [audio]}, "turnComplete": True}})
    else:
        yield _json({"type": "session.updated"})
        yield _json({"type": "response.audio.delta", "delta": _b64(pcm)})
        yield _json({"type": "response.done", "response": {"status": "cancelled"}})
        for cid, name, args in calls:
            item = {"type": "function_call", "call_id": cid, "name": name, "arguments": _json(args)}
            yield _json({"type": "response.done", "response": {"output": [item]}})
        yield _json({"type": "response.audio_transcript.delta", "delta": text})
        yield _json({"type": "response.audio.delta", "delta": _b64(pcm)})
        yield _json({"type": "response.done"})


def _sent_kind(frame: Frame):
    if isinstance(frame, bytes):
        return decode_doubao_frame(frame)["event"]
    data = json.loads(frame)
    if "realtimeInput" in data:
        return "realtimeInput." + next(iter(data["realtimeInput"]))
    return data.get("type", next(iter(data)))


async def simulate_session(provider: str, **options) -> dict:
    transport = MemoryTransport()
    adapter = create_adapter(provider, transport, **options)
    transport.incoming.extend(_script(adapter))
    events, results = [], {}
    handlers = {"end_call": lambda **kw: {"ended": True},
                "create_booking": lambda **kw: {"booking_id": "demo-booking"}}
    await adapter.connect()
    try:
        await adapter.send_audio(bytes(2 * adapter.input_rate // 50))
        await adapter.end_input()
        interrupted = False
        async for event in adapter:
            if event["type"] == "audio_delta":
                event = dict(event, audio=_b64(event["audio"]))
                if not interrupted:
                    await adapter.barge_in()
                    await adapter.end_input()
                    interrupted = True
            if event["type"] == "tool_call":
                call_id = event["call_id"]
                results[call_id] = await adapter.dispatch_tool(call_id, handlers)
            events.append(event)
            if event["type"] == "turn_complete" and not transport.incoming:
                break
    finally:
        await adapter.close()
    return {"provider": provider, "language": adapter.language, "events": events,
            "tool_results": results, "sent": [_sent_kind(f) for f in transport.sent]}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, _json({"error": message}) + "\n")


def main(argv=None) -> int:
    parser = _Parser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list-protocols")
    for command in ("handshake-preview", "simulate-session"):
        p = sub.add_parser(command)
        p.add_argument("provider_id", nargs="?", choices=tuple(PROTOCOLS))
        p.add_argument("--provider", choices=tuple(PROTOCOLS))
        p.add_argument("--language", default="zh-CN")
        p.add_argument("--model")
        p.add_argument("--voice")
        p.add_argument("--input-rate", type=int, choices=RATES, default=16000)
        p.add_argument("--output-rate", type=int, choices=RATES, default=24000)
    options = vars(parser.parse_args(argv))
    command = options.pop("command")
    if command == "list-protocols":
        result = {"protocols": list_protocols()}
    else:
        provider, positional = options.pop("provider"), options.pop("provider_id")
        if bool(provider) == bool(positional):
            parser.error("supply exactly one provider ID, positionally or via --provider")
        provider = provider or positional
        options["session_id"] = _DEMO_ID
        try:
            if command == "handshake-preview":
                result = create_adapter(provider, **options).handshake_preview()
            else:
                result = asyncio.run(simulate_session(provider, **options))
        except ValueError as exc:
            parser.error(str(exc))
    print(_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
