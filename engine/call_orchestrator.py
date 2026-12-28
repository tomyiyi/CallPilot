"""CallPilot v3 per-call orchestration and JSON Lines transport (Python 3.10+)."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from functools import partial
from importlib import import_module
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any, AsyncIterator, Callable, Iterable, Literal, Mapping, Sequence
import uuid

try:
    import fcntl
except ImportError:  # Windows still gets atomic replacement and in-process locking.
    fcntl = None


def _sibling(name: str):
    """Allow partial installations without hiding a sibling's internal import bugs."""
    qualified = f"{__package__}.{name}" if __package__ else name
    try:
        return import_module(qualified)
    except ModuleNotFoundError as error:
        if error.name != qualified:
            raise
        return None


safety_guard = _sibling("safety_guard")
hfp_diagnostics = _sibling("hfp_diagnostics")
provider_router = _sibling("provider_router")
audio_arbiter = _sibling("audio_arbiter")
bilingual_subtitles = _sibling("bilingual_subtitles")
postcall_analyzer = _sibling("postcall_analyzer")


def _json(data: Any) -> str:
    # Escape even Unicode line separators for line-oriented readers.
    return json.dumps(data, allow_nan=False, separators=(",", ":"))


@dataclass(frozen=True)
class PreflightVerdict:
    verdict: Literal["proceed", "warn_failover", "block"]
    primary: str
    provider: str | None = None
    reasons: tuple[str, ...] = ()
    safety_reason: str | None = None
    hfp_status: str | None = None
    hfp_issues: tuple[str, ...] = ()
    route_reason: str | None = None
    fallbacks: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.verdict != "block"

    def to_dict(self) -> dict:
        return {**asdict(self), "allowed": self.allowed}


_booking_lock = threading.Lock()


@contextmanager
def _locked_directory(directory: Path):
    # The destination inode changes on replace. Lock its stable parent instead.
    with _booking_lock:
        if fcntl is None:
            yield
            return
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite booking value")
    return number


def _load_bookings(path: Path) -> tuple[list[dict], bytes | None]:
    """Separate malformed data from filesystem errors, which must stop the append."""
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        return [], None
    try:
        rows = json.loads(original.decode("utf-8-sig"), parse_constant=_finite_float,
                          parse_float=_finite_float)
        if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
            return rows, None
    except (ValueError, RecursionError):
        pass
    return [], original


def _write_synced(directory: Path, prefix: str, suffix: str, data: bytes) -> Path:
    # NamedTemporaryFile creates a private file exclusively, including for backups.
    handle = tempfile.NamedTemporaryFile(dir=directory, prefix=prefix, suffix=suffix, delete=False)
    path = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def append_booking(path: str | Path, record: Mapping[str, Any]) -> Path | None:
    """Atomically append and return the backup path if a damaged store was recovered."""
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked_directory(path.parent):
        rows, corrupt = _load_bookings(path)
        rows.append(dict(record))
        data = json.dumps(rows, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        temporary = _write_synced(path.parent, f".{path.name}.", ".tmp", data.encode("utf-8"))
        try:
            backup = None
            if corrupt is not None:
                # Keep the original in place until its exact bytes are safely backed up.
                backup = _write_synced(path.parent, f"{path.name}.corrupt-", ".bak", corrupt)
            os.replace(temporary, path)
            return backup
        finally:
            temporary.unlink(missing_ok=True)


class _SourceOnly:
    """Minimal cue adapter when the translation module is absent."""

    def __init__(self):
        self.last: dict[str, dict] = {}

    def process(self, chunk: dict, *, target_language: str) -> dict | None:
        key = chunk["segment_id"]
        previous = self.last.get(key)
        if previous:
            before, after = previous.get("sequence"), chunk.get("sequence")
            if previous["is_final"] or previous == chunk:
                return None
            if before is not None and after is not None and after < before:
                return None
        self.last[key] = chunk
        return dict(cue_id=key, speaker=chunk["speaker"], start_ms=chunk["start_ms"],
                    end_ms=chunk["end_ms"], is_final=chunk["is_final"],
                    source_language=chunk["language"], target_language=target_language,
                    source_text=chunk["text"], translated_text="", translation_available=False)


def _chunk(value: Any) -> dict:
    """Normalize JSON and TranscriptChunk inputs before mutating the ASR assembler."""
    row = value.to_dict() if hasattr(value, "to_dict") else value
    if not isinstance(row, Mapping):
        raise TypeError("expected an ASR object")
    text = row["text"]
    speaker = row.get("speaker", "caller")
    start = row.get("start_ms", row.get("start", 0))
    end = row.get("end_ms", row.get("end", start))
    final = row.get("is_final", row.get("final", row.get("isFinal", False)))
    sequence = row.get("sequence", row.get("seq"))
    language = row.get("language", row.get("lang", "auto"))
    if not isinstance(text, str) or not isinstance(speaker, str) or not speaker.strip():
        raise ValueError("invalid text or speaker")
    if not isinstance(language, str) or (sequence is not None and type(sequence) is not int):
        raise ValueError("invalid language or sequence")
    if any(type(t) not in (int, float) or not math.isfinite(t) for t in (start, end)):
        raise ValueError("expected finite ASR times")
    if start < 0 or end < start or not isinstance(final, bool):
        raise ValueError("invalid ASR interval or final flag")
    speaker = speaker.strip().lower()
    key = row.get("segment_id", row.get("id", f"{speaker}:{start:g}"))
    if type(key) not in (str, int) or not str(key).strip():
        raise ValueError("invalid segment id")
    return dict(segment_id=str(key), text=text, speaker=speaker, start_ms=start, end_ms=end,
                is_final=final, sequence=sequence, language=language)


def _target(chunk: dict) -> str:
    if bilingual_subtitles is None:
        return "auto"
    source = bilingual_subtitles.normalize_language(chunk["language"])
    if source == "auto":
        source = bilingual_subtitles.detect_language(chunk["text"])
    return "zh" if source == "en" else "en"


class _AudioSink:
    """Synchronously merge arbiter events to preserve ordering with ASR and controls."""

    dropped_events = 0

    def __init__(self, events: asyncio.Queue, receive: Callable):
        self.events = events
        self.receive = receive

    def publish(self, line: str, *, final: bool = False) -> bool:
        self.receive(json.loads(line))
        return True


class CallOrchestrator:
    """Own one call, one event loop and one JSONL reader.

    Live calls supply an AudioPort. Inject a router to use its existing health
    snapshot, or omit it to probe. Use offline_call() for a hardware-free run.
    """

    def __init__(
        self, number: str, *, audio=None, sco=None, call_id: str | None = None,
        prompt: str | None = None, now: datetime | None = None, timezone_name: str = "UTC",
        primary: str = "gemini_live", language: str = "en", target_language: str | None = None,
        bookings_path: str | Path | None = "bookings.json",
        guard_db: str | Path = "safety_guard.sqlite3", guard=None, hfp_check=None,
        router=None, arbiter_factory=None, pipeline=None, analyzer=None,
        silence_seconds: float = 12.0, undo_seconds: float = 3.0,
    ):
        if timezone_name not in ("UTC", "Asia/Shanghai"):
            raise ValueError("timezone_name must be UTC or Asia/Shanghai")
        for seconds in (silence_seconds, undo_seconds):
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("timer intervals must be finite and positive")
        self.number = number
        self.prompt = prompt
        self.call_id = call_id or str(uuid.uuid4())
        self.now = now
        self.timezone_name = timezone_name
        self.primary = primary
        self.language = language
        self.target_language = target_language
        self.bookings_path = bookings_path
        self.guard_db = guard_db
        self.guard = guard
        self.hfp_check = hfp_check or getattr(hfp_diagnostics, "run_preflight", None)
        self.router = router
        self._audio, self._sco = audio, sco
        self._factory = arbiter_factory or getattr(audio_arbiter, "AudioArbiter", None)
        self.silence_seconds = silence_seconds
        self.undo_seconds = undo_seconds
        self.pipeline = pipeline
        if pipeline is None:
            self.pipeline = (bilingual_subtitles.BilingualSubtitlePipeline()
                             if bilingual_subtitles else _SourceOnly())
        self.analyzer = analyzer or getattr(postcall_analyzer, "analyze", None)
        self.verdict: PreflightVerdict | None = None
        self.arbiter = None
        self.recap: dict | None = None
        self.booking_saved = False
        self.booking_backup: str | None = None
        self.errors: list[str] = []
        self._lines: asyncio.Queue[str | None] = asyncio.Queue()
        self._sequence = 0
        self._started = False
        self._session: asyncio.Task | None = None
        self._countdown: asyncio.TimerHandle | None = None
        self._asr_lock = asyncio.Lock()
        self._finals: dict[str, dict] = {}
        self._aborted = False

    def _safety(self, reserve: bool):
        def check(guard):
            operation = guard.record_call if reserve else guard.check_call
            return operation(self.number, now=self.now, prompt=self.prompt)

        if self.guard is not None:
            return check(self.guard)
        with safety_guard.SafetyGuard(database_path=self.guard_db, timezone=self.timezone_name) as guard:
            return check(guard)

    async def _check_safety(self, verdict: PreflightVerdict, *, reserve: bool) -> PreflightVerdict:
        if self.guard is None and safety_guard is None:
            return replace(verdict, verdict="block", reasons=("safety_unavailable",))
        try:
            decision = await asyncio.to_thread(self._safety, reserve)
            if decision.allowed is True:
                return replace(verdict, safety_reason=decision.reason)
            reason = decision.reason
        except ValueError:
            reason = "invalid_safety_input"
        except Exception:
            reason = "safety_error"
        return replace(verdict, verdict="block", reasons=(reason,), safety_reason=reason)

    async def preflight(self) -> PreflightVerdict:
        """Preview readiness without reserving quota, opening audio or emitting events."""
        result = await self._check_safety(PreflightVerdict("proceed", self.primary), reserve=False)
        if not result.allowed:
            return result
        if self.hfp_check is None:
            return replace(result, verdict="block", reasons=("hfp_unavailable",))
        try:
            report = await asyncio.to_thread(self.hfp_check, quick=True)
            issues = tuple(issue for check in report.checks.values() for issue in check.issues)
            result = replace(result, hfp_status=report.status, hfp_issues=issues)
        except Exception:
            return replace(result, verdict="block", reasons=("hfp_error",))
        if result.hfp_status not in ("pass", "warn"):
            return replace(result, verdict="block", reasons=("hfp_failed",))

        router = self.router
        if router is None and provider_router is None:
            return replace(result, verdict="block", reasons=("router_unavailable",))
        try:
            if router is None:
                router = provider_router.VoiceRouter()
                await router.probe()
            plan = router.select(self.primary, language=self.language, mode="duplex")
            result = replace(result, provider=plan.selected, route_reason=plan.reason,
                             fallbacks=tuple(plan.fallbacks))
        except Exception:
            return replace(result, verdict="block", reasons=("router_error",))
        if not result.provider:
            return replace(result, verdict="block", reasons=("no_healthy_provider",))
        reasons = []
        if result.hfp_status == "warn":
            reasons.append("hfp_warning")
        if result.provider != self.primary:
            reasons.append("provider_failover")
        if reasons:
            return replace(result, verdict="warn_failover", reasons=tuple(reasons))
        return result

    @property
    def state(self) -> str:
        if self.arbiter is not None:
            return self.arbiter.state.name
        return "BLOCKED" if self.verdict and not self.verdict.allowed else "IDLE"

    def _emit(self, event: str, **fields) -> None:
        route = self.arbiter.route.name if self.arbiter is not None else "MUTED"
        line = _json(dict(schema_version=1, call_id=self.call_id, seq=self._sequence + 1,
                          event=event, time=asyncio.get_running_loop().time(),
                          state=self.state, route=route, **fields))
        self._sequence += 1
        self._lines.put_nowait(line + "\n")

    async def events(self) -> AsyncIterator[str]:
        """Single reader. Drain live or after shutdown, including the final recap."""
        while True:
            line = await self._lines.get()
            if line is None:
                return
            yield line

    def _tick(self, deadline: float) -> None:
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if remaining > 0:
            self._emit("hangup_countdown", status="pending", deadline=deadline,
                       remaining_ms=math.ceil(remaining * 1000))
            if remaining > 1:
                self._countdown = loop.call_later(1, self._tick, deadline)

    def _audio_event(self, row: dict) -> None:
        kind = row.pop("event")
        for common in ("state", "route", "schema_version", "time"):
            row.pop(common, None)
        if kind == "transition":
            self._emit("state", **row)
            if row["previous"] == "HANGUP_PENDING":
                if self._countdown is not None:
                    self._countdown.cancel()
                    self._countdown = None
                self._emit("hangup_countdown", status=row["reason"], remaining_ms=0)
        elif kind == "hangup_pending":
            self._tick(row["deadline"])
        elif kind in ("whisper_queued", "whisper_overflow"):
            self._emit("state", reason=kind, **row)
        elif kind in ("silence_alert", "takeover"):
            self._emit(kind, **row)
        elif kind == "released":
            self.errors.extend(row["errors"])

    async def _prepare(self) -> PreflightVerdict:
        verdict = await self.preflight()
        if not verdict.allowed:
            return verdict
        if self._factory is None or self._audio is None:
            return replace(verdict, verdict="block", reasons=("audio_unavailable",))
        try:
            arbiter = self._factory(
                self._audio, self._sco, event_sink=_AudioSink(self._lines, self._audio_event),
                silence_seconds=self.silence_seconds, undo_seconds=self.undo_seconds,
            )
        except Exception:
            return replace(verdict, verdict="block", reasons=("audio_setup_failed",))
        verdict = await self._check_safety(verdict, reserve=True)
        if verdict.allowed:
            self.arbiter = arbiter
        return verdict

    async def start(self) -> PreflightVerdict:
        """Recheck safety and reserve once before ringing. A block ends the stream."""
        if self._started:
            raise RuntimeError("one orchestrator per call")
        self._started = True
        try:
            self.verdict = await self._prepare()
            self._emit("preflight", **self.verdict.to_dict())
            if not self.verdict.allowed:
                return self.verdict
            self._reference = self.now or datetime.now(timezone.utc)
            ready = asyncio.get_running_loop().create_future()
            self._session = asyncio.create_task(self._run_audio(ready))
            try:
                answered = await asyncio.shield(ready)
            except asyncio.CancelledError:
                await self.end()
                raise
            if not answered:
                await self.wait_closed()
                raise RuntimeError("audio startup failed")
            return self.verdict
        finally:
            if self._session is None:
                self._lines.put_nowait(None)

    async def _run_audio(self, ready: asyncio.Future) -> None:
        try:
            async with self.arbiter as audio:
                audio.ring()
                audio.answer()
                ready.set_result(True)
                await audio.wait_released()
        except Exception as error:
            self.errors.append(type(error).__name__)
        finally:
            if not ready.done():
                ready.set_result(False)
            try:
                # An accepted final may still be translating when audio closes.
                async with self._asr_lock:
                    await asyncio.to_thread(self._closeout)
                self._emit("recap", recap=self.recap, booking_saved=self.booking_saved,
                           booking_backup=self.booking_backup, errors=self.errors)
            finally:
                self._lines.put_nowait(None)

    async def wait_closed(self) -> dict | None:
        """Wait for automatic hangup, audio failure or explicit end."""
        if self._session is not None:
            await asyncio.shield(self._session)
        return self.recap

    async def end(self) -> dict | None:
        """Remote disconnect or host teardown. Repeated callers share closeout."""
        try:
            if self._session is not None and self.state != "RELEASED":
                await self.arbiter.release()
        finally:
            await self.wait_closed()
        return self.recap

    async def __aenter__(self) -> CallOrchestrator:
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._aborted = exc_type is not None
        await self.end()

    def _active(self):
        if self.arbiter is None or self.state in ("IDLE", "RELEASED"):
            raise RuntimeError("no active call")
        return self.arbiter

    def takeover(self) -> None:
        self._active().takeover()

    def resume_ai(self) -> None:
        self._active().resume_ai()

    def whisper(self, text: str) -> None:
        self._active().queue_whisper(text)

    async def next_whisper(self) -> str | None:
        if self.state == "RELEASED":
            return None
        return await self._active().next_whisper()

    def request_hangup(self) -> None:
        self._active().request_hangup()

    def undo_hangup(self) -> bool:
        return self._active().undo_hangup()

    async def feed_asr(self, chunk: Any) -> dict | None:
        """Serialize ASR updates off the audio loop. Never translate control messages."""
        async with self._asr_lock:
            self._active()
            if self.state == "HANGUP_PENDING":
                raise RuntimeError("hangup pending")
            row = _chunk(chunk)
            cue = await asyncio.to_thread(self.pipeline.process, row,
                                          target_language=self.target_language or _target(row))
            if cue is None:
                return None
            data = dict(cue) if isinstance(cue, Mapping) else cue.to_dict()
            if row["is_final"] and row["text"].strip():
                self._finals[row["segment_id"]] = row
            self._emit("subtitle_cue", cue=data)
            return data

    def _closeout(self) -> None:
        rows = sorted(self._finals.values(), key=lambda item: (item["start_ms"], item["end_ms"]))
        turns = []
        for row in rows:
            speaker = row["speaker"]
            role = "assistant" if speaker in {
                "assistant", "ai", "agent", "human", "mic", "客服", "助手", "坐席", "智能助手"
            } else "caller"
            turns.append(_json({"speaker": role, "text": row["text"]}))
        self.recap = dict(call_id=self.call_id, turn_count=len(turns), outcome="unresolved",
                          appointment=None, booking_record=None)
        if self.analyzer is None:
            self.errors.append("analyzer_unavailable")
            return
        try:
            recap = self.analyzer("\n".join(turns), format="jsonl", now=self._reference,
                                  timezone=self.timezone_name, call_id=self.call_id)
            _json(recap)
            slot = (recap.get("appointment") or {}).get("start")
            record = recap.get("booking_record")
            eligible = (recap["outcome"] in ("confirmed", "rescheduled") and slot
                        and record and record.get("scheduled_at") == slot)
            self.recap = recap
        except Exception:
            self.errors.append("analysis_failed")
            return
        if eligible and self.bookings_path is not None and not self._aborted:
            try:
                backup = append_booking(self.bookings_path, record)
                self.booking_backup = backup.name if backup else None
                self.booking_saved = True
            except (OSError, TypeError, ValueError, RecursionError):
                self.errors.append("booking_write_failed")


class _SilentPort:
    """AudioPort for simulations. No hardware, dialing or outgoing media."""

    def set_route(self, route) -> None:
        pass

    async def wait_writable(self) -> None:
        await asyncio.sleep(0)

    def write_pcm(self, frame: bytes) -> None:
        pass

    async def aclose(self) -> None:
        pass


def offline_call(number: str = "+12025550100", *, rtt_ms: float = 80, **options) -> CallOrchestrator:
    """Use the real checks with synthetic inputs, a fresh guard and a silent port."""
    options.setdefault("audio", _SilentPort())
    options.setdefault("now", datetime(2026, 12, 28, 12, tzinfo=timezone.utc))
    options.setdefault("guard_db", ":memory:")
    options.setdefault("bookings_path", None)
    if hfp_diagnostics is not None and options.get("hfp_check") is None:
        phone = hfp_diagnostics.Device("Demo", "iPhone", True, paired=True, hfp=True,
                                       codec="mSBC", sample_rate_hz=16000)
        probes = hfp_diagnostics.Probes(lambda: [phone], lambda *_: True, lambda: True)
        options["hfp_check"] = partial(hfp_diagnostics.run_preflight, probes)
    if provider_router is not None and options.get("router") is None:
        router = provider_router.VoiceRouter()
        primary = options.get("primary", provider_router.DEFAULT_PRIMARY)
        readings = {"qwen_omni": 135, "gemini_live": 100, primary: rtt_ms}
        for name, reading in readings.items():
            if name in router.circuits:
                router.circuits[name].record(provider_router.Health(reading))
        options["router"] = router
    return CallOrchestrator(number, **options)


async def replay(call: CallOrchestrator, commands: Iterable[Mapping[str, Any]]) -> dict | None:
    """Execute a recorded command stream. A pending hangup at EOF retains its deadline."""
    async with call:
        if not call.verdict.allowed:
            return None
        for row in commands:
            if call.state == "RELEASED":
                break
            action = row.get("event", "asr")
            if action == "asr":
                await call.feed_asr(row.get("chunk", row))
            elif action in ("Cmd+T", "takeover"):
                call.takeover()
            elif action == "resume_ai":
                call.resume_ai()
            elif action == "whisper":
                call.whisper(row["text"])
            elif action == "hangup":
                call.request_hangup()
            elif action == "undo_hangup":
                call.undo_hangup()
            elif action == "end":
                break
            elif action == "wait":
                seconds = row["seconds"]
                if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
                    raise ValueError("invalid wait duration")
                try:
                    await asyncio.wait_for(call.wait_closed(), seconds)
                except asyncio.TimeoutError:
                    pass
            else:
                raise ValueError("unknown replay event")
            # A simulated provider consumes the private FIFO only under AI ownership.
            while call.state == "WHISPER_INJECT":
                await call.next_whisper()
            await asyncio.sleep(0)
        else:
            if call.state == "HANGUP_PENDING":
                await call.wait_closed()
    return call.recap


_DEMO_SILENCE_SECONDS = 0.05
_DEMO = (
    {"id": "1", "text": "你"},
    {"id": "1", "text": "你好", "final": True},
    {"event": "wait", "seconds": 2 * _DEMO_SILENCE_SECONDS},
    {"event": "Cmd+T"},
    {"event": "whisper", "text": "Check the new time"},
    {"event": "resume_ai"},
    {"event": "hangup"},
    {"event": "undo_hangup"},
    {"id": "2", "speaker": "assistant", "start_ms": 1500,
     "text": "Your appointment is confirmed for tomorrow at 3 pm.", "final": True},
)


def _read_commands(path: str) -> list[dict]:
    def parse(lines: Iterable[str]) -> list[dict]:
        rows = [json.loads(line) for line in lines if line.strip()]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("expected JSON objects")
        return rows

    if path == "-":
        return parse(sys.stdin)
    with Path(path).open(encoding="utf-8") as stream:
        return parse(stream)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preflight", "dry-run", "replay"):
        sub = commands.add_parser(name)
        sub.add_argument("--number", help="E.164 destination, required for live preflight")
        sub.add_argument("--primary", default="gemini_live")
        sub.add_argument("--language", default="en")
        sub.add_argument("--target-language")
        sub.add_argument("--rtt-ms", type=float, help="simulate primary RTT (default 80)")
        sub.add_argument("--now", help="ISO 8601 reference time")
        sub.add_argument("--timezone", choices=("UTC", "Asia/Shanghai"), default="UTC")
        if name == "preflight":
            sub.add_argument("--live", action="store_true", help="run real HFP and provider probes")
            sub.add_argument("--guard-db", type=Path, help="use an existing guard database")
        if name == "replay":
            sub.add_argument("file", nargs="?", default="-", help="command JSONL file or stdin")
            sub.add_argument("--bookings", type=Path, default=Path("bookings.json"))
            sub.add_argument("--no-save", action="store_true")
    return parser.parse_args(argv)


async def _cli(args: argparse.Namespace) -> int:
    options = dict(primary=args.primary, language=args.language, target_language=args.target_language,
                   timezone_name=args.timezone)
    if args.now:
        options["now"] = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
    if args.number:
        options["number"] = args.number
    if args.command == "preflight" and args.guard_db:
        options["guard_db"] = args.guard_db
    if args.command == "preflight" and args.live:
        if not args.number or args.rtt_ms is not None:
            raise ValueError("live preflight needs a number and real measurements")
        call = CallOrchestrator(**options)
    else:
        if args.rtt_ms is not None:
            options["rtt_ms"] = args.rtt_ms
        if args.command == "dry-run":
            options["silence_seconds"] = _DEMO_SILENCE_SECONDS
        if args.command == "replay" and not args.no_save:
            options["bookings_path"] = args.bookings
        call = offline_call(**options)
    if args.command == "preflight":
        verdict = await call.preflight()
        print(_json(verdict.to_dict()))
        return 0 if verdict.allowed else 1

    async def forward() -> None:
        async for line in call.events():
            print(line, end="", flush=True)

    rows = _DEMO if args.command == "dry-run" else _read_commands(args.file)
    reader = asyncio.create_task(forward())
    try:
        await replay(call, rows)
    finally:
        await reader
    return 0 if call.verdict.allowed and not call.errors else 1


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return asyncio.run(_cli(_parse_args(argv)))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError, asyncio.QueueFull) as error:
        print(_json({"error": type(error).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
