"""Run with python -m pytest -q test_audio_arbiter.py. No async plugin required."""

import asyncio
import json
import math
import struct
import time
from contextlib import asynccontextmanager
from functools import wraps

import pytest

from audio_arbiter import (
    AudioArbiter, CallPilotEventSink, CallState, InvalidTransition, ReleaseError, Route,
    pcm16_rms,
)


def async_test(test):
    @wraps(test)
    def run(*args, **kwargs):
        asyncio.run(test(*args, **kwargs))
    return run


@pytest.fixture
def silence():
    return bytes(320 * 2)  # 20 ms at 16 kHz


@pytest.fixture
def speech():
    return struct.pack("<320h", *([1000, -1000] * 160))


class Handle:
    def __init__(self):
        self.closes = 0
        self.close_started = asyncio.Event()
        self.allow_close = asyncio.Event()
        self.allow_close.set()
        self.failure = None

    async def aclose(self):
        self.closes += 1
        self.close_started.set()
        await self.allow_close.wait()
        if self.failure:
            raise self.failure


class Port(Handle):
    def __init__(self):
        super().__init__()
        self.routes = []
        self.writes = []
        self.buffer = []
        self.writable = asyncio.Event()
        self.writable.set()
        self.waiting = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.delay_cancel = False
        self.fail_route = None
        self.fail_write = False

    def set_route(self, route):
        if route is self.fail_route:
            raise OSError("route failed")
        if route is Route.MUTED:
            self.buffer.clear()
        else:
            assert self.routes[-1] is Route.MUTED, "must break before make"
        self.routes.append(route)

    async def wait_writable(self):
        self.waiting.set()
        try:
            await self.writable.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            if not self.delay_cancel:
                raise
            await self.writable.wait()

    def write_pcm(self, frame):
        if self.fail_write:
            raise OSError("write failed")
        assert self.routes[-1] is not Route.MUTED
        assert self.closes == 0
        self.writes.append((self.routes[-1], frame))
        self.buffer.append(frame)


@asynccontextmanager
async def active(port=None, sco=None, **options):
    async with AudioArbiter(port or Port(), sco, **options) as call:
        call.ring()
        call.answer()
        yield call


def records(call, kind=None):
    result = []
    while not call.events.empty():
        item = json.loads(call.events.get_nowait())
        call.events.task_done()
        if kind is None or item["event"] == kind:
            result.append(item)
    return result


async def next_record(call, kind):
    async def read():
        while True:
            item = json.loads(await call.events.get())
            call.events.task_done()
            if item["event"] == kind:
                return item
    return await asyncio.wait_for(read(), 1)


async def tick():
    # A due TimerHandle is queued behind tasks already ready on this iteration.
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.fixture
def advance(monkeypatch):
    """Advance the real loop's monotonic clock without sleeping for seconds."""
    def jump(seconds):
        loop = asyncio.get_running_loop()
        previous = loop.time
        monkeypatch.setattr(loop, "time", lambda: previous() + seconds)
    return jump


def test_rms_20ms_frames(silence, speech):
    assert pcm16_rms(silence) == 0
    assert pcm16_rms(speech) == 1000


def test_rms_little_endian_signed_extremes():
    assert pcm16_rms(b"\x00\x80") == 32768
    assert pcm16_rms(b"\xff\x7f") == 32767
    assert pcm16_rms(struct.pack("<4h", -3, 0, 4, 0)) == 2.5


def test_rms_sine_wave():
    samples = [round(12000 * math.sin(2 * math.pi * i / 16)) for i in range(320)]
    assert pcm16_rms(struct.pack("<320h", *samples)) == pytest.approx(12000 / math.sqrt(2), abs=1)


@pytest.mark.parametrize("frame, error", [
    (b"", ValueError), (b"\x00", ValueError), (bytearray(2), TypeError), ("hi", TypeError),
])
def test_bad_pcm(frame, error):
    with pytest.raises(error):
        pcm16_rms(frame)


@pytest.mark.parametrize("option, value", [
    ("silence_seconds", 0), ("silence_seconds", float("inf")),
    ("undo_seconds", -1), ("undo_seconds", float("nan")),
    ("rms_threshold", -1), ("rms_threshold", 32768), ("rms_threshold", float("nan")),
    ("pcm_capacity", 0), ("whisper_capacity", 1.5), ("silence_mode", "unknown"),
])
def test_invalid_config(option, value):
    with pytest.raises(ValueError):
        AudioArbiter(Port(), **{option: value})


@async_test
async def test_lifecycle_json_and_terminal_state():
    port, sco = Port(), Handle()
    async with AudioArbiter(port, sco) as call:
        assert (call.state, call.route) == (CallState.IDLE, Route.MUTED)
        call.ring()
        assert (call.state, call.route) == (CallState.RINGING, Route.MUTED)
        call.answer()
        call.takeover()
        call.resume_ai()
        call.request_hangup()
        await call.commit_hangup()
    assert call.state is CallState.RELEASED
    assert port.closes == sco.closes == 1
    transitions = records(call, "transition")
    states = ["IDLE", "RINGING", "AI_ACTIVE", "HUMAN_TAKEOVER", "AI_ACTIVE",
              "HANGUP_PENDING", "RELEASED"]
    assert [r["state"] for r in transitions] == states[1:]
    assert [r["previous"] for r in transitions] == states[:-1]
    times = [r["time"] for r in transitions]
    assert times == sorted(times)
    assert transitions[-1]["reason"] == "hangup_committed"


@async_test
async def test_reject_commands_before_enter_and_reentry():
    call = AudioArbiter(Port())
    with pytest.raises(InvalidTransition):
        call.ring()
    async with call:
        with pytest.raises(InvalidTransition):
            await call.__aenter__()
    with pytest.raises(InvalidTransition):
        await call.__aenter__()


@async_test
async def test_illegal_commands_are_side_effect_free(speech):
    port = Port()
    async with AudioArbiter(port) as call:
        def reject(*operations):
            before = (call.state, port.routes.copy(), call.events.qsize())
            for operation in operations:
                with pytest.raises(InvalidTransition):
                    operation()
            assert before == (call.state, port.routes, call.events.qsize())

        common = (call.answer, call.takeover, call.resume_ai, call.undo_hangup)
        media = (lambda: call.ai, lambda: call.mic, lambda: call.queue_whisper("x"),
                 lambda: call.observe_caller(speech))
        reject(*common, *media, call.request_hangup)
        call.ring()
        reject(call.ring, call.takeover, call.resume_ai, call.undo_hangup, *media)
        call.answer()
        reject(call.ring, call.answer, call.resume_ai, call.undo_hangup, lambda: call.mic)
        with pytest.raises(InvalidTransition):
            await call.commit_hangup()
        call.queue_whisper("x")
        reject(call.ring, call.answer, call.resume_ai, call.undo_hangup, lambda: call.mic)
        call.takeover()
        reject(call.ring, call.answer, call.takeover, call.undo_hangup, lambda: call.ai)
        call.request_hangup()
        reject(call.ring, call.answer, call.takeover, call.resume_ai, call.request_hangup, *media)
        await call.release()
        reject(call.ring, *common, *media, call.request_hangup)
        with pytest.raises(InvalidTransition):
            await call.commit_hangup()


@async_test
async def test_takeover_under_50ms_with_full_blocked_queue(speech, silence):
    port = Port()
    async with active(port, pcm_capacity=1024) as call:
        tts = call.ai
        assert tts.send(speech)
        await tick()
        assert port.buffer == [speech]
        port.waiting.clear()
        port.writable.clear()
        for _ in range(1024):
            assert tts.send(speech)
        await asyncio.wait_for(port.waiting.wait(), 1)
        started = time.perf_counter()
        call.takeover()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.050
        assert tts.pending == 0 and not tts.send(speech)
        assert port.buffer == []
        assert port.routes == [Route.MUTED, Route.AI, Route.MUTED, Route.MIC]
        assert call.mic.send(silence)
        event, = records(call, "takeover")
        assert event["elapsed_ms"] < 50 and event["within_budget"]
        assert event["ai_muted"] and event["mic_open"]
        assert event["dropped_frames"] == 1024
        await asyncio.wait_for(port.cancelled.wait(), 1)
        port.writable.set()
        await tick()
        assert port.writes == [(Route.AI, speech), (Route.MIC, silence)]


@async_test
async def test_late_cancel_completion_cannot_replay_after_resume(speech, silence):
    port = Port()
    port.writable.clear()
    port.delay_cancel = True
    async with active(port) as call:
        old = call.ai
        old.send(speech)
        await asyncio.wait_for(port.waiting.wait(), 1)
        call.takeover()
        mic = call.mic
        mic.send(speech)
        try:
            await asyncio.wait_for(port.cancelled.wait(), 1)
            call.resume_ai()
            assert call.ai is not old
            assert not old.send(speech) and not mic.send(speech)
            assert call.ai.send(silence)
        finally:
            port.writable.set()
        await tick()
        assert port.writes == [(Route.AI, silence)]


@async_test
async def test_pcm_full_rejects_newest_and_preserves_order(speech, silence):
    port = Port()
    async with active(port, pcm_capacity=2) as call:
        with pytest.raises(ValueError):
            call.ai.send(b"x")
        call.ai.send(speech)
        call.ai.send(silence)
        with pytest.raises(asyncio.QueueFull):
            call.ai.send(speech)
        await tick()
        assert call.ai.pending == 0
        assert port.writes == [(Route.AI, speech), (Route.AI, silence)]


@async_test
async def test_concurrent_producers_and_repeated_switches(speech, silence):
    port = Port()

    async def produce(source, frame):
        for _ in range(4):
            await asyncio.sleep(0)
            if not source.send(frame):
                break

    async with active(port) as call:
        producers = []
        for _ in range(25):
            producers.append(asyncio.create_task(produce(call.ai, speech)))
            await tick()
            await tick()
            call.takeover()
            assert call.observe_caller(speech) == 1000
            producers.append(asyncio.create_task(produce(call.mic, silence)))
            await tick()
            await tick()
            call.resume_ai()
        await asyncio.gather(*producers)
    assert set(port.writes) == {(Route.AI, speech), (Route.MIC, silence)}


@async_test
async def test_two_takeover_commands_have_one_winner():
    async with active() as call:
        async def command():
            await asyncio.sleep(0)
            call.takeover()
        results = await asyncio.gather(command(), command(), return_exceptions=True)
        assert results.count(None) == 1
        assert sum(isinstance(r, InvalidTransition) for r in results) == 1
        assert call.route is Route.MIC
        assert len(records(call, "takeover")) == 1


@async_test
async def test_whispers_are_silent_fifo_and_preserve_active_writer(speech):
    port = Port()
    async with active(port) as call:
        tts = call.ai
        tts.send(speech)
        call.queue_whisper("first command")
        call.queue_whisper("second command")
        assert call.state is CallState.WHISPER_INJECT
        assert call.ai is tts
        assert await call.next_whisper() == "first command"
        assert call.state is CallState.WHISPER_INJECT
        assert await call.next_whisper() == "second command"
        assert call.state is CallState.AI_ACTIVE
        await tick()
        assert port.routes == [Route.MUTED, Route.AI]
        assert port.writes == [(Route.AI, speech)]
        assert "command" not in json.dumps(records(call))


@async_test
async def test_takeover_wins_whisper_wakeup_race():
    async with active() as call:
        reader = asyncio.create_task(call.next_whisper())
        await tick()
        call.queue_whisper("first")
        call.takeover()
        call.queue_whisper("second")
        await tick()
        assert call.route is Route.MIC and not reader.done()
        call.resume_ai()
        assert call.state is CallState.WHISPER_INJECT
        assert await asyncio.wait_for(reader, 1) == "first"
        assert await call.next_whisper() == "second"


@async_test
async def test_whisper_capacity_and_input_validation():
    async with active(whisper_capacity=1) as call:
        for invalid in ("  ", "", b"bytes"):
            with pytest.raises(ValueError):
                call.queue_whisper(invalid)
        assert call.state is CallState.AI_ACTIVE
        call.queue_whisper("keep")
        with pytest.raises(asyncio.QueueFull):
            call.queue_whisper("reject")
        assert await call.next_whisper() == "keep"


@async_test
async def test_concurrent_whisper_consumers_and_release():
    async with active() as call:
        readers = [asyncio.create_task(call.next_whisper()) for _ in range(3)]
        await tick()
        call.queue_whisper("once")
        await tick()
        assert sum(reader.done() for reader in readers) == 1
    results = await asyncio.wait_for(asyncio.gather(*readers), 1)
    assert results.count("once") == 1 and results.count(None) == 2


@async_test
async def test_watchdog_real_timer_detects_missing_frames():
    async with active(silence_seconds=0.02) as call:
        event = await next_record(call, "silence_alert")
        assert event["channel"] == "both"
        assert event["silent_seconds"] >= 0.02
        assert event["ai_rms"] is event["caller_rms"] is None


@async_test
async def test_default_12s_silence_one_alert_until_new_voice(advance, silence, speech):
    async with active() as call:
        advance(11)
        call.ai.send(silence)
        assert call.observe_caller(silence) == 0
        await tick()
        assert not records(call, "silence_alert")
        advance(1.1)
        await tick()
        event, = records(call, "silence_alert")
        assert 12 <= event["silent_seconds"] < 13
        assert event["ai_rms"] == event["caller_rms"] == 0
        advance(20)
        call.observe_caller(silence)
        await tick()
        assert not records(call, "silence_alert")
        call.ai.send(speech)
        await tick()
        advance(12)
        await tick()
        event, = records(call, "silence_alert")
        assert event["ai_rms"] == 1000


@pytest.mark.parametrize("channel", ["caller", "ai"])
@async_test
async def test_either_side_speaking_postpones_joint_alert(channel, speech, advance):
    async with active() as call:
        advance(9)
        if channel == "caller":
            call.observe_caller(speech)
        else:
            call.ai.send(speech)
        await tick()
        advance(4)
        await tick()
        assert not records(call, "silence_alert")
        advance(9)
        await tick()
        event, = records(call, "silence_alert")
        assert event["channel"] == "both"
        assert event[f"{channel}_rms"] == 1000


@async_test
async def test_independent_silence_alerts_rearm_per_channel(advance, speech):
    async with active(silence_mode="each") as call:
        advance(8)
        call.observe_caller(speech)
        advance(5)
        await tick()
        assert [e["channel"] for e in records(call, "silence_alert")] == ["ai"]
        call.ai.send(speech)
        await tick()
        advance(8)
        await tick()
        assert [e["channel"] for e in records(call, "silence_alert")] == ["caller"]
        advance(5)
        await tick()
        assert [e["channel"] for e in records(call, "silence_alert")] == ["ai"]


@async_test
async def test_rms_at_threshold_is_quiet(advance, speech):
    async with active(rms_threshold=1000) as call:
        advance(10)
        call.ai.send(speech)
        call.observe_caller(speech)
        await tick()
        advance(3)
        await tick()
        assert len(records(call, "silence_alert")) == 1


@async_test
async def test_blocked_tts_is_not_activity(advance, speech):
    port = Port()
    port.writable.clear()
    async with active(port) as call:
        advance(10)
        call.ai.send(speech)
        await tick()
        advance(3)
        await tick()
        event, = records(call, "silence_alert")
        assert event["ai_rms"] is None


@async_test
async def test_watchdog_only_runs_in_ai_states(advance, speech):
    async with AudioArbiter(Port(), undo_seconds=60) as call:
        call.ring()
        advance(20)
        await tick()
        call.answer()
        advance(10)
        call.queue_whisper("silent")
        advance(3)
        await tick()
        event, = records(call, "silence_alert")
        assert event["state"] == "WHISPER_INJECT"
        call.observe_caller(speech)
        call.takeover()
        advance(20)
        await tick()
        call.resume_ai()
        advance(8)
        await tick()
        call.request_hangup()
        advance(20)
        await tick()
        assert call.undo_hangup()
        advance(8)
        await tick()
        assert not records(call, "silence_alert")
        advance(5)
        await tick()
        assert len(records(call, "silence_alert")) == 1
        call.observe_caller(speech)
    advance(20)
    await tick()
    assert not records(call, "silence_alert")


@pytest.mark.parametrize("previous", [
    CallState.RINGING, CallState.AI_ACTIVE, CallState.WHISPER_INJECT, CallState.HUMAN_TAKEOVER,
])
@async_test
async def test_undo_exact_state_without_pcm_replay(previous, advance, speech):
    port, sco = Port(), Handle()
    async with AudioArbiter(port, sco) as call:
        call.ring()
        if previous is not CallState.RINGING:
            call.answer()
        if previous is CallState.WHISPER_INJECT:
            call.queue_whisper("remember")
        if previous is CallState.HUMAN_TAKEOVER:
            call.takeover()
        route = call.route
        if route is not Route.MUTED:
            old = call.ai if route is Route.AI else call.mic
            old.send(speech)
        call.request_hangup()
        assert call.state is CallState.HANGUP_PENDING and call.route is Route.MUTED
        assert port.routes[-1] is Route.MUTED
        if route is not Route.MUTED:
            assert old.pending == 0 and not old.send(speech)
        advance(2.5)
        assert call.undo_hangup()
        advance(1)
        await tick()
        assert call.state is previous and call.route is route
        assert port.closes == sco.closes == 0 and not port.writes
        if previous is CallState.WHISPER_INJECT:
            assert await call.next_whisper() == "remember"
    assert port.closes == sco.closes == 1


@async_test
async def test_default_three_second_deadline_and_automatic_commit(advance):
    port, sco = Port(), Handle()
    async with active(port, sco) as call:
        call.request_hangup()
        pending, = records(call, "hangup_pending")
        assert pending["deadline"] - pending["time"] == pytest.approx(3, abs=0.01)
        advance(2.5)
        await tick()
        assert port.closes == sco.closes == 0
        advance(0.6)
        await asyncio.wait_for(call.wait_released(), 1)
        assert call.state is CallState.RELEASED
        assert port.closes == sco.closes == 1
        assert records(call, "transition")[-1]["reason"] == "hangup_expired"


@async_test
async def test_real_timer_expiration():
    async with active(undo_seconds=0.025) as call:
        start = time.monotonic()
        call.request_hangup()
        await asyncio.wait_for(call.wait_released(), 1)
        assert time.monotonic() - start >= 0.025
        assert call.state is CallState.RELEASED


@async_test
async def test_late_undo_loses_even_before_timer_callback(advance):
    async with active() as call:
        call.request_hangup()
        advance(3.1)
        assert call.undo_hangup() is False
        assert call.state is CallState.RELEASED


@async_test
async def test_cancelled_deadline_cannot_commit_a_later_request(advance):
    async with active() as call:
        call.request_hangup()
        advance(2)
        call.undo_hangup()
        call.request_hangup()
        advance(2)
        await tick()
        assert call.state is CallState.HANGUP_PENDING
        assert call.undo_hangup()


@async_test
async def test_commit_vs_undo_has_one_winner():
    async with active() as call:
        call.request_hangup()

        async def undo():
            return call.undo_hangup()

        commit_result, undo_result = await asyncio.gather(
            call.commit_hangup(), undo(), return_exceptions=True,
        )
        if undo_result is True:
            assert isinstance(commit_result, InvalidTransition)
            assert call.state is CallState.AI_ACTIVE
        else:
            assert isinstance(undo_result, InvalidTransition)
            assert commit_result is None and call.state is CallState.RELEASED


@async_test
async def test_hangup_suspends_pending_whisper_delivery():
    async with active() as call:
        call.queue_whisper("hold")
        call.request_hangup()
        reader = asyncio.create_task(call.next_whisper())
        await tick()
        assert not reader.done()
        call.undo_hangup()
        assert await asyncio.wait_for(reader, 1) == "hold"


@async_test
async def test_context_exception_releases_and_propagates():
    port, sco = Port(), Handle()
    with pytest.raises(ValueError, match="body"):
        async with active(port, sco):
            raise ValueError("body")
    assert port.closes == sco.closes == 1
    assert port.routes[-1] is Route.MUTED


@async_test
async def test_cancellation_of_call_owner_closes_both_handles(speech):
    port, sco = Port(), Handle()
    port.writable.clear()

    async def owner():
        async with active(port, sco) as call:
            call.ai.send(speech)
            await asyncio.Future()

    task = asyncio.create_task(owner())
    await asyncio.wait_for(port.waiting.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert port.closes == sco.closes == 1
    assert port.cancelled.is_set()


@async_test
async def test_cancellation_during_context_exit_waits_for_cleanup():
    port, sco = Port(), Handle()
    port.allow_close.clear()

    async def owner():
        async with active(port, sco):
            pass

    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(port.close_started.wait(), 1)
        task.cancel()
        await tick()
        assert not task.done()
        task.cancel()
        await tick()
        assert not task.done()
    finally:
        port.allow_close.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert port.closes == sco.closes == 1


@async_test
async def test_unexpected_port_cancellation_cannot_leave_a_dead_writer(speech):
    class DisconnectedPort(Port):
        async def wait_writable(self):
            raise asyncio.CancelledError

    port, sco = DisconnectedPort(), Handle()
    with pytest.raises(ReleaseError) as caught:
        async with active(port, sco) as call:
            call.ai.send(speech)
            await tick()
            assert call.state is CallState.RELEASED
    assert isinstance(caught.value.errors[0], asyncio.CancelledError)
    assert port.closes == sco.closes == 1


@async_test
async def test_cancelled_release_waiter_and_concurrent_cleanup():
    port, sco = Port(), Handle()
    port.allow_close.clear()
    async with active(port, sco) as call:
        call.request_hangup()
        waiter = asyncio.create_task(call.commit_hangup())
        try:
            await asyncio.wait_for(port.close_started.wait(), 1)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            others = [asyncio.create_task(call.release()) for _ in range(10)]
            await tick()
            assert not any(task.done() for task in others)
        finally:
            port.allow_close.set()
        await asyncio.wait_for(asyncio.gather(*others), 1)
    await call.release()
    assert port.closes == sco.closes == 1
    assert len(records(call, "released")) == 1


@async_test
async def test_shared_handle_is_closed_only_once():
    port = Port()
    async with active(port, port) as call:
        await call.release()
    assert port.closes == 1


@async_test
async def test_close_errors_are_collected_and_cleanup_is_not_retried():
    port, sco = Port(), Handle()
    port.failure = OSError("audio close")
    sco.failure = RuntimeError("SCO close")
    with pytest.raises(ReleaseError) as caught:
        async with active(port, sco) as call:
            pass
    assert caught.value.errors == (port.failure, sco.failure)
    with pytest.raises(ReleaseError):
        await call.release()
    assert port.closes == sco.closes == 1
    event, = records(call, "released")
    assert event["errors"] == ["OSError", "RuntimeError"]


@async_test
async def test_initial_mute_failure_still_releases():
    port, sco = Port(), Handle()
    port.fail_route = Route.MUTED
    with pytest.raises(OSError, match="route failed"):
        async with AudioArbiter(port, sco):
            pytest.fail("unexpected successful entry")
    assert port.closes == sco.closes == 1


@async_test
async def test_failed_mic_open_fails_closed(speech):
    port, sco = Port(), Handle()
    async with active(port, sco) as call:
        old = call.ai
        port.fail_route = Route.MIC
        with pytest.raises(OSError, match="route failed"):
            call.takeover()
        assert call.state is CallState.RELEASED and not old.send(speech)
        assert port.routes[-1] is Route.MUTED
    assert port.closes == sco.closes == 1


@async_test
async def test_mute_failure_on_exit_does_not_skip_handles():
    port, sco = Port(), Handle()
    with pytest.raises(ReleaseError):
        async with active(port, sco):
            port.fail_route = Route.MUTED
    assert port.closes == sco.closes == 1


@async_test
async def test_playback_failure_triggers_release_and_surfaces_error(speech):
    port, sco = Port(), Handle()
    port.fail_write = True
    with pytest.raises(ReleaseError) as caught:
        async with active(port, sco) as call:
            call.ai.send(speech)
            await asyncio.wait_for(port.close_started.wait(), 1)
            assert call.state is CallState.RELEASED
    assert isinstance(caught.value.errors[0], OSError)
    assert port.closes == sco.closes == 1


@async_test
async def test_event_backpressure_never_blocks_control():
    async with active() as call:
        for _ in range(100):
            call.takeover()
            call.resume_ai()
        assert call.events.full() and call.dropped_events > 0
    assert records(call)[-1]["event"] == "released"


@pytest.mark.parametrize("options", [
    {"max_whispers": 0}, {"max_whispers": True}, {"max_whispers": -2},
    {"max_whispers": 1.5}, {"max_whispers": 1, "whisper_capacity": 2},
    {"whisper_overflow": "ignore"},
])
def test_invalid_whisper_backpressure_options(options):
    with pytest.raises(ValueError):
        AudioArbiter(Port(), **options)


@pytest.mark.parametrize("policy", ["reject", "drop_oldest", "drop-oldest"])
@pytest.mark.parametrize("human", [False, True])
@async_test
async def test_whisper_overflow_event_fifo_and_privacy(policy, human):
    async with active(max_whispers=2, whisper_overflow=policy) as call:
        if human:
            call.takeover()
        call.queue_whisper("private one")
        call.queue_whisper("private two")
        before = call.state, call.route
        if policy == "reject":
            with pytest.raises(asyncio.QueueFull):
                call.queue_whisper("private three")
            expected = ["private one", "private two"]
        else:
            call.queue_whisper("private three")
            expected = ["private two", "private three"]
        assert (call.state, call.route) == before
        assert json.loads(call.snapshot())["pending_whispers"] == 2
        events = records(call)
        assert "private" not in json.dumps(events) + call.snapshot()
        overflow, = [e for e in events if e["event"] == "whisper_overflow"]
        assert overflow["pending"] == overflow["max_whispers"] == 2
        assert overflow["policy"] == policy.replace("-", "_")
        assert overflow["action"] == ("rejected" if policy == "reject" else "dropped_oldest")
        assert sum(e["event"] == "whisper_queued" for e in events) == (2 if policy == "reject" else 3)
        if human:
            call.resume_ai()
        assert [await call.next_whisper(), await call.next_whisper()] == expected
        assert call.state is CallState.AI_ACTIVE


@async_test
async def test_snapshot_schema_is_a_single_side_effect_free_json_line():
    async with AudioArbiter(Port()) as call:
        line = call.snapshot()
        assert line.endswith("\n") and len(line.splitlines()) == 1
        data = json.loads(line)
        assert isinstance(data["time"], float)
        assert data == {
            "schema_version": 1, "event": "snapshot", "time": data["time"],
            "state": "IDLE", "route": "MUTED", "pending_whispers": 0,
            "ai_rms_dbfs": None, "caller_rms_dbfs": None, "hangup_remaining_ms": None,
        }
        assert call.events.empty()
        call.ring()
        call.answer()
        call.queue_whisper("quiet\ncommand")
        before = call.events.qsize()
        data = json.loads(call.snapshot())
        assert call.events.qsize() == before
        assert (data["state"], data["route"], data["pending_whispers"]) == (
            "WHISPER_INJECT", "AI", 1,
        )
        assert "command" not in call.snapshot()
    data = json.loads(call.snapshot())
    assert (data["state"], data["route"], data["pending_whispers"]) == ("RELEASED", "MUTED", 0)


@async_test
async def test_snapshot_levels_follow_committed_ai_and_caller_across_routes(silence, speech):
    port = Port()
    port.writable.clear()
    async with active(port) as call:
        call.observe_caller(silence)
        call.ai.send(struct.pack("<h", -16384))
        await tick()
        data = json.loads(call.snapshot())
        assert data["caller_rms_dbfs"] == -120 and data["ai_rms_dbfs"] is None
        port.writable.set()
        await tick()
        call.takeover()
        call.mic.send(speech)
        call.observe_caller(struct.pack("<h", -32768))
        await tick()
        data = json.loads(call.snapshot())
        assert data["state"] == "HUMAN_TAKEOVER" and data["route"] == "MIC"
        assert data["caller_rms_dbfs"] == 0
        assert data["ai_rms_dbfs"] == pytest.approx(-6.0206, abs=0.0001)
        call.resume_ai()
        assert json.loads(call.snapshot())["ai_rms_dbfs"] == data["ai_rms_dbfs"]
        call.ai.send(silence)
        await tick()
        assert json.loads(call.snapshot())["ai_rms_dbfs"] == -120


@async_test
async def test_snapshot_hangup_countdown_and_late_callback(advance):
    async with active() as call:
        call.request_hangup()
        pending = json.loads(call.snapshot())
        assert pending["state"] == "HANGUP_PENDING" and pending["route"] == "MUTED"
        assert 2900 <= pending["hangup_remaining_ms"] <= 3000
        advance(1.5)
        assert 1400 <= json.loads(call.snapshot())["hangup_remaining_ms"] <= 1500
        assert call.undo_hangup()
        assert json.loads(call.snapshot())["hangup_remaining_ms"] is None
        call.request_hangup()
        advance(4)
        assert json.loads(call.snapshot())["hangup_remaining_ms"] == 0
        assert call.state is CallState.HANGUP_PENDING
        await asyncio.wait_for(call.wait_released(), 1)
        assert json.loads(call.snapshot())["hangup_remaining_ms"] is None


@async_test
async def test_event_sink_forwards_snapshots_and_events_through_release():
    sink = CallPilotEventSink()
    lines = []

    async def send(line):
        lines.append(line)

    async with active(event_sink=sink) as call:
        forwarding = asyncio.create_task(sink.forward(send))
        sink.publish(call.snapshot())
        call.takeover()
    await asyncio.wait_for(forwarding, 1)
    await asyncio.wait_for(sink.events.join(), 1)
    assert all(line.endswith("\n") and len(line.splitlines()) == 1 for line in lines)
    events = [json.loads(line) for line in lines]
    assert all(event["schema_version"] == 1 for event in events)
    assert [event["event"] for event in events] == [
        "transition", "transition", "snapshot", "transition", "takeover",
        "transition", "released",
    ]


@async_test
async def test_late_snapshot_cannot_replace_terminal_event_in_small_sink():
    sink = CallPilotEventSink(max_events=1)
    async with active(event_sink=sink) as call:
        assert sink.publish(call.snapshot())
    assert not sink.publish(call.snapshot())
    lines = []

    async def send(line):
        lines.append(line)

    await asyncio.wait_for(sink.forward(send), 1)
    assert [json.loads(line)["event"] for line in lines] == ["released"]
    assert sink.dropped_events == 4


@async_test
async def test_rapid_flapping_with_saturated_pcm_and_stalled_event_stream(silence, speech):
    port = Port()
    port.writable.clear()
    port.delay_cancel = True
    sink = CallPilotEventSink(max_events=8)
    stalled = asyncio.Event()
    unblock = asyncio.Event()
    delivered = []

    async def slow_send(line):
        stalled.set()
        await unblock.wait()
        delivered.append(json.loads(line))

    async with active(port, event_sink=sink, max_whispers=1, whisper_overflow="drop_oldest") as call:
        forwarding = asyncio.create_task(sink.forward(slow_send))
        try:
            await asyncio.wait_for(stalled.wait(), 1)
            for i in range(100):
                ai = call.ai
                for _ in range(32):
                    ai.send(speech)
                await asyncio.sleep(0)
                call.takeover()
                call.queue_whisper(str(i))
                mic = call.mic
                for _ in range(32):
                    mic.send(speech)
                await asyncio.sleep(0)
                call.resume_ai()
                assert ai.pending == mic.pending == 0
                assert not ai.send(speech) and not mic.send(speech)
            assert await call.next_whisper() == "99"
            assert call.dropped_events > 0 and sink.events.full()
            assert not port.writes and port.cancelled.is_set()
            call.ai.send(silence)
        finally:
            port.writable.set()
            unblock.set()
        await tick()
        assert port.writes == [(Route.AI, silence)]
    await asyncio.wait_for(forwarding, 1)
    await asyncio.wait_for(sink.events.join(), 1)
    assert delivered[-1]["event"] == "released"
    assert port.closes == 1
