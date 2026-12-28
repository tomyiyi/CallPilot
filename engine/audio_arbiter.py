"""Single-event-loop HFP call control and PCM arbitration for Python 3.10+."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections import deque
from enum import Enum, auto
from struct import iter_unpack
from typing import Awaitable, Callable, Protocol


class CallState(Enum):
    IDLE = auto()
    RINGING = auto()
    AI_ACTIVE = auto()
    HUMAN_TAKEOVER = auto()
    WHISPER_INJECT = auto()
    HANGUP_PENDING = auto()
    RELEASED = auto()


class Route(Enum):
    MUTED = auto()
    AI = auto()
    MIC = auto()


class InvalidTransition(RuntimeError):
    """An operation is illegal in the current call state."""


class ReleaseError(RuntimeError):
    """One or more audio operations failed. All handles have been attempted."""

    def __init__(self, errors: list[BaseException]):
        self.errors = tuple(errors)
        super().__init__(", ".join(type(error).__name__ for error in errors))


class CallPilotEventSink:
    """One call's bounded JSON Lines stream. Transport I/O runs in forward()."""

    def __init__(self, max_events: int = 256):
        if type(max_events) is not int or max_events < 1:
            raise ValueError("max_events must be a positive integer")
        self.events: asyncio.Queue[str] = asyncio.Queue(maxsize=max_events)
        self.dropped_events = 0
        self._closed = False

    def publish(self, line: str, *, final: bool = False) -> bool:
        """Enqueue one line. Late UI polling cannot evict the terminal event."""
        if self._closed:
            return False
        if not line.endswith("\n") or line.count("\n") != 1 or "\r" in line:
            raise ValueError("expected a single LF-terminated JSON line")
        if self.events.full():
            self.events.get_nowait()
            self.events.task_done()
            self.dropped_events += 1
        self.events.put_nowait(line)
        self._closed = final
        return True

    async def forward(self, send: Callable[[str], Awaitable[None]]) -> None:
        """Deliver lines in order through the final released event."""
        while True:
            line = await self.events.get()
            try:
                await send(line)
                if self._closed and self.events.empty():
                    return
            finally:
                self.events.task_done()


class AsyncHandle(Protocol):
    async def aclose(self) -> None: ...


class AudioPort(AsyncHandle, Protocol):
    """Nonblocking adapter. Only wait_writable and aclose may suspend."""

    def set_route(self, route: Route) -> None:
        """MUTED must cut TX and discard all buffered output synchronously."""
        ...

    async def wait_writable(self) -> None:
        """Wait for capacity for one frame. Never transmit from this method."""
        ...

    def write_pcm(self, frame: bytes) -> None:
        """Commit one PCM16LE mono 16 kHz frame to the selected route."""
        ...


def _validate_pcm(frame: bytes) -> None:
    if not isinstance(frame, bytes):
        raise TypeError("PCM must be immutable bytes")
    if not frame or len(frame) % 2:
        raise ValueError("expected one or more complete PCM16 samples")


def pcm16_rms(frame: bytes) -> float:
    """Return RMS in signed 16-bit sample units, including -32768 correctly."""
    _validate_pcm(frame)
    energy = sum(x * x for (x,) in iter_unpack("<h", frame))
    return math.sqrt(energy / (len(frame) // 2))


def _dbfs(rms: float | None) -> float | None:
    if rms is None:
        return None
    # Swift JSONDecoder requires finite numbers, including for digital silence.
    return 20 * math.log10(max(rms / 32768, 1e-6))


class PCMInput:
    """A bounded, revocable input for one uninterrupted TX activation."""

    def __init__(self, capacity: int):
        self._loop = asyncio.get_running_loop()
        self._capacity = capacity
        self._frames: deque[bytes] = deque()
        self._ready = asyncio.Event()
        self._closed = False

    @property
    def pending(self) -> int:
        return len(self._frames)

    def send(self, frame: bytes) -> bool:
        """Return False if revoked. Raise QueueFull instead of blocking control."""
        if self._closed:
            return False
        if asyncio.get_running_loop() is not self._loop:
            raise InvalidTransition("send PCM on the owning event loop")
        _validate_pcm(frame)
        if self.pending >= self._capacity:
            raise asyncio.QueueFull
        self._frames.append(frame)
        self._ready.set()
        return True

    def _revoke(self) -> int:
        self._closed = True
        dropped = self.pending
        self._frames.clear()
        return dropped


class _Watchdog:
    """One monotonic timer. Activity can only push its deadline later."""

    def __init__(self, seconds: float, threshold: float, mode: str, emit: Callable[..., None]):
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("silence_seconds must be finite and positive")
        if not math.isfinite(threshold) or not 0 <= threshold < 32768:
            raise ValueError("rms_threshold must be in [0, 32768)")
        if mode not in ("both", "each"):
            raise ValueError("silence_mode must be 'both' or 'each'")
        self.seconds = seconds
        self.threshold = threshold
        self.mode = mode
        self._emit = emit
        self._timer: asyncio.TimerHandle | None = None
        self._reported: set[str] = set()

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._last = dict.fromkeys(("caller", "ai"), self._loop.time())
        self._rms: dict[str, float | None] = {"caller": None, "ai": None}
        self._reported.clear()
        self._schedule()

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def observe(self, channel: str, frame: bytes) -> float:
        rms = pcm16_rms(frame)
        self._rms[channel] = rms
        if rms > self.threshold:
            self._last[channel] = self._loop.time()
            key = "both" if self.mode == "both" else channel
            if key in self._reported:
                self._reported.remove(key)
                self._schedule()
        return rms

    def _schedule(self) -> None:
        self.stop()
        now = self._loop.time()
        starts = {"both": max(self._last.values())} if self.mode == "both" else self._last
        deadlines = []
        for key, start in starts.items():
            if key in self._reported:
                continue
            deadline = start + self.seconds
            if now < deadline:
                deadlines.append(deadline)
            else:
                self._reported.add(key)
                self._emit("silence_alert", channel=key, silent_seconds=now - start,
                           caller_rms=self._rms["caller"], ai_rms=self._rms["ai"])
        if deadlines:
            self._timer = self._loop.call_at(min(deadlines), self._schedule)


_AI_STATES = (CallState.AI_ACTIVE, CallState.WHISPER_INJECT)
_LIVE_STATES = (*_AI_STATES, CallState.HUMAN_TAKEOVER)


def _route(state: CallState) -> Route:
    if state in _AI_STATES:
        return Route.AI
    if state is CallState.HUMAN_TAKEOVER:
        return Route.MIC
    return Route.MUTED


class AudioArbiter:
    """Own one call. Use async with, and invoke all methods on its event loop.

    Control operations never yield between validation, revocation and routing.
    The audio writer, watchdog, undo deadline and cleanup run asynchronously.
    """

    def __init__(
        self,
        audio: AudioPort,
        sco: AsyncHandle | None = None,
        *,
        pcm_capacity: int = 32,
        max_whispers: int | None = None,
        whisper_overflow: str = "reject",
        whisper_capacity: int | None = None,
        event_sink: CallPilotEventSink | None = None,
        silence_seconds: float = 12.0,
        rms_threshold: float = 200.0,
        silence_mode: str = "both",
        undo_seconds: float = 3.0,
    ):
        if not math.isfinite(undo_seconds) or undo_seconds <= 0:
            raise ValueError("undo_seconds must be finite and positive")
        if whisper_capacity is not None:
            if max_whispers is not None:
                raise ValueError("specify only one of max_whispers and whisper_capacity")
            max_whispers = whisper_capacity
        if max_whispers is None:
            max_whispers = 32
        if whisper_overflow == "drop-oldest":
            whisper_overflow = "drop_oldest"
        if whisper_overflow not in ("reject", "drop_oldest"):
            raise ValueError("whisper_overflow must be 'reject' or 'drop_oldest'")
        for capacity in (pcm_capacity, max_whispers):
            if type(capacity) is not int or capacity < 1:
                raise ValueError("queue capacities must be positive integers")
        self._audio = audio
        self._sco = None if sco is audio else sco
        self._pcm_capacity = pcm_capacity
        self._whispers: deque[str] = deque(maxlen=max_whispers)
        self._whisper_overflow = whisper_overflow
        self._whisper_ready = asyncio.Event()
        self._watchdog = _Watchdog(silence_seconds, rms_threshold, silence_mode, self._emit)
        self._undo_seconds = undo_seconds
        self._timer: asyncio.TimerHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._state = CallState.IDLE
        self._input: PCMInput | None = None
        self._writer: asyncio.Task | None = None
        self._writers: set[asyncio.Task] = set()
        self._cleanup: asyncio.Task | None = None
        self._released = asyncio.Event()
        self._errors: list[BaseException] = []
        self._caller_rms: float | None = None
        self._ai_rms: float | None = None
        self.event_sink = event_sink if event_sink is not None else CallPilotEventSink()
        self.events = self.event_sink.events

    @property
    def dropped_events(self) -> int:
        return self.event_sink.dropped_events

    @property
    def state(self) -> CallState:
        return self._state

    @property
    def route(self) -> Route:
        return _route(self.state)

    @property
    def ai(self) -> PCMInput:
        """Capture this input once when starting a TTS producer."""
        self._require(*_AI_STATES)
        assert self._input is not None
        return self._input

    @property
    def mic(self) -> PCMInput:
        self._require(CallState.HUMAN_TAKEOVER)
        assert self._input is not None
        return self._input

    async def __aenter__(self) -> AudioArbiter:
        if self._loop is not None:
            raise InvalidTransition("arbiter is single-use")
        self._loop = asyncio.get_running_loop()
        try:
            self._audio.set_route(Route.MUTED)
        except Exception:
            await self.release()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        # An owner may be cancelled during teardown itself. Keep the event loop
        # alive for both closes, then propagate cancellation to its caller.
        interrupted = None
        while True:
            try:
                await self.release()
                break
            except asyncio.CancelledError as cancellation:
                interrupted = cancellation
        if interrupted is not None:
            raise interrupted

    def _require(self, *states: CallState) -> asyncio.AbstractEventLoop:
        if self._loop is None or asyncio.get_running_loop() is not self._loop:
            raise InvalidTransition("use async with on the owning event loop")
        if states and self.state not in states:
            expected = ", ".join(s.name for s in states)
            raise InvalidTransition(f"expected {expected}, got {self.state.name}")
        return self._loop

    def _event_line(self, event: str, now: float, **fields) -> str:
        return json.dumps({
            "schema_version": 1, "event": event, "time": now,
            "state": self.state.name, "route": self.route.name, **fields,
        }, allow_nan=False, separators=(",", ":")) + "\n"

    def snapshot(self) -> str:
        """Return one JSON line without changing state or consuming events."""
        now = self._require().time()
        remaining = None
        if self.state is CallState.HANGUP_PENDING:
            remaining = max(0, math.ceil((self._deadline - now) * 1000))
        return self._event_line(
            "snapshot", now, pending_whispers=len(self._whispers),
            caller_rms_dbfs=_dbfs(self._caller_rms), ai_rms_dbfs=_dbfs(self._ai_rms),
            hangup_remaining_ms=remaining,
        )

    def _emit(self, event: str, **fields) -> None:
        line = self._event_line(event, asyncio.get_running_loop().time(), **fields)
        self.event_sink.publish(line, final=event == "released")

    async def _pump(self, source: PCMInput) -> None:
        try:
            while self._input is source:
                await source._ready.wait()
                await self._audio.wait_writable()
                # Even an adapter that delayed cancellation cannot commit stale PCM.
                if self._input is not source:
                    return
                frame = source._frames.popleft()
                if not source.pending:
                    source._ready.clear()
                self._audio.write_pcm(frame)
                if self.route is Route.AI:
                    self._ai_rms = self._watchdog.observe("ai", frame)
                await asyncio.sleep(0)  # yield to control even on a fast sink
        except (Exception, asyncio.CancelledError) as error:
            if self._input is source:
                # An arbiter-initiated cancellation always revokes the input first.
                self._begin_release("audio_error", error)

    def _stop_tx(self) -> int:
        self._watchdog.stop()
        if self._input is None:
            return 0
        dropped = self._input._revoke()
        self._input = None
        if self._writer is not None and self._writer is not asyncio.current_task():
            self._writer.cancel()
        self._writer = None
        return dropped

    def _enter_state(self, target: CallState, reason: str, dropped: int) -> None:
        previous, self._state = self.state, target
        if target in (CallState.WHISPER_INJECT, CallState.RELEASED):
            self._whisper_ready.set()
        else:
            self._whisper_ready.clear()
        self._emit("transition", previous=previous.name, reason=reason, dropped_frames=dropped)

    def _move(self, target: CallState, reason: str) -> int:
        """Apply a validated command. Whisper-only transitions preserve the writer."""
        dropped = 0
        route = _route(target)
        if route is not self.route:
            dropped = self._stop_tx()
            try:
                if self.route is not Route.MUTED:
                    self._audio.set_route(Route.MUTED)
                if route is not Route.MUTED:
                    self._audio.set_route(route)
                    self._input = PCMInput(self._pcm_capacity)
                    self._writer = asyncio.create_task(self._pump(self._input))
                    self._writers.add(self._writer)
                    self._writer.add_done_callback(self._writers.discard)
                    if route is Route.AI:
                        self._watchdog.start()
            except Exception:
                self._begin_release("route_error")
                raise
        self._enter_state(target, reason, dropped)
        return dropped

    def ring(self) -> None:
        self._require(CallState.IDLE)
        self._move(CallState.RINGING, "ring")

    def answer(self) -> None:
        self._require(CallState.RINGING)
        self._move(CallState.AI_ACTIVE, "answer")

    def takeover(self) -> None:
        """Cmd+T. Invalidate the old producer before opening the microphone."""
        started = time.perf_counter()
        self._require(*_AI_STATES)
        dropped = self._move(CallState.HUMAN_TAKEOVER, "takeover")
        elapsed = (time.perf_counter() - started) * 1000
        self._emit("takeover", dropped_frames=dropped, elapsed_ms=elapsed,
                   within_budget=elapsed < 50, ai_muted=True, mic_open=True)

    def resume_ai(self) -> None:
        self._require(CallState.HUMAN_TAKEOVER)
        target = CallState.WHISPER_INJECT if self._whispers else CallState.AI_ACTIVE
        self._move(target, "resume_ai")

    def observe_caller(self, frame: bytes) -> float:
        """Observe incoming SCO independently of the TX path."""
        self._require(*_LIVE_STATES)
        if self.route is Route.AI:
            self._caller_rms = self._watchdog.observe("caller", frame)
        else:
            self._caller_rms = pcm16_rms(frame)
        return self._caller_rms

    def queue_whisper(self, text: str) -> None:
        self._require(*_LIVE_STATES)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("whisper must be nonblank text")
        if len(self._whispers) == self._whispers.maxlen:
            reject = self._whisper_overflow == "reject"
            self._emit("whisper_overflow", policy=self._whisper_overflow,
                       action="rejected" if reject else "dropped_oldest",
                       pending=len(self._whispers), max_whispers=self._whispers.maxlen)
            if reject:
                raise asyncio.QueueFull
            # A bounded deque evicts exactly its oldest entry on append.
        self._whispers.append(text)
        if self.state is CallState.AI_ACTIVE:
            self._move(CallState.WHISPER_INJECT, "whisper")
        self._emit("whisper_queued", pending=len(self._whispers))

    async def next_whisper(self) -> str | None:
        """Wait for AI ownership and queued text, or return None on release."""
        self._require()
        while True:
            await self._whisper_ready.wait()
            if self.state is CallState.RELEASED:
                return None
            if self.state is CallState.WHISPER_INJECT:
                text = self._whispers.popleft()
                if not self._whispers:
                    self._move(CallState.AI_ACTIVE, "whispers_delivered")
                return text

    def request_hangup(self) -> None:
        loop = self._require(CallState.RINGING, *_LIVE_STATES)
        self._restore = self.state
        self._move(CallState.HANGUP_PENDING, "hangup_requested")
        self._deadline = loop.time() + self._undo_seconds
        self._timer = loop.call_at(self._deadline, self._expire)
        self._emit("hangup_pending", deadline=self._deadline)

    def _expire(self) -> None:
        loop = asyncio.get_running_loop()
        if loop.time() < self._deadline:  # early timer wakeup
            self._timer = loop.call_at(self._deadline, self._expire)
        else:
            self._begin_release("hangup_expired")

    def undo_hangup(self) -> bool:
        loop = self._require(CallState.HANGUP_PENDING)
        # The deadline also applies if a busy loop hasn't run its timer yet.
        if loop.time() >= self._deadline:
            self._begin_release("hangup_expired")
            return False
        assert self._timer is not None
        self._timer.cancel()
        self._timer = None
        self._move(self._restore, "hangup_undone")
        return True

    async def commit_hangup(self) -> None:
        self._require(CallState.HANGUP_PENDING)
        self._begin_release("hangup_committed")
        await self.wait_released()

    def _begin_release(self, reason: str, error: BaseException | None = None) -> None:
        if self.state is CallState.RELEASED:
            return
        if error is not None:
            self._errors.append(error)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._whispers.clear()
        dropped = self._stop_tx()
        if self.route is not Route.MUTED or reason == "route_error":
            try:
                self._audio.set_route(Route.MUTED)
            except Exception as mute_error:
                self._errors.append(mute_error)
        self._enter_state(CallState.RELEASED, reason, dropped)
        self._cleanup = asyncio.create_task(self._close_handles())

    async def _close_handles(self) -> None:
        for handle in (self._audio, self._sco):
            if handle is None:
                continue
            try:
                await handle.aclose()
            except (Exception, asyncio.CancelledError) as error:
                self._errors.append(error)
        await asyncio.gather(*self._writers, return_exceptions=True)
        self._emit("released", errors=[type(e).__name__ for e in self._errors])
        self._released.set()

    async def wait_released(self) -> None:
        """Wait for automatic or explicit cleanup without starting it."""
        self._require()
        await self._released.wait()
        if self._errors:
            raise ReleaseError(self._errors) from self._errors[0]

    async def release(self) -> None:
        """Initiate cleanup once. Cancellation of a waiter cannot cancel cleanup."""
        self._require()
        self._begin_release("release")
        await self.wait_released()
