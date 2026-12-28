"""Offline integration tests across all six CallPilot siblings."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import wraps
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import pytest

import audio_arbiter as audio
import bilingual_subtitles as subtitles
import call_orchestrator as bus
import hfp_diagnostics as hfp
import postcall_analyzer
import provider_router as providers
from safety_guard import SafetyGuard


NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
NUMBER = "+12025550100"  # Reserved fictional number.
CONFIRMED = "Your appointment is confirmed for tomorrow at 3 pm."
MOVED = "Appointment rescheduled to Friday at 10:00."
SCRIPT = Path(bus.__file__).resolve()
FRAME = b"\x00\x10" * 320


def scenario(function):
    """Run each async test on its own loop with no pytest plugins."""
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


def final(text, key="a", **kwargs):
    return dict(id=key, text=text, final=True, **kwargs)


async def drain(call):
    return [json.loads(line) async for line in call.events()]


async def until(reader, kind):
    async for line in reader:
        event = json.loads(line)
        if event["event"] == kind:
            return event
    pytest.fail(f"stream ended before {kind}")


class Port:
    def __init__(self):
        self.routes = []
        self.frames = asyncio.Queue()
        self.closes = 0

    def set_route(self, route):
        self.routes.append(route.name)

    async def wait_writable(self):
        await asyncio.sleep(0)

    def write_pcm(self, frame):
        self.frames.put_nowait((self.routes[-1], frame))

    async def aclose(self):
        self.closes += 1


@scenario
async def test_complete_call_with_live_reader_and_booking(tmp_path):
    path = tmp_path / "bookings.json"
    call = bus.offline_call(bookings_path=path, call_id="example")
    reader = asyncio.create_task(drain(call))
    recap = await bus.replay(call, [
        {"id": "a", "text": "你"},
        final("你好"),
        {"event": "whisper", "text": "private reminder"},
        final(CONFIRMED, "b", speaker="assistant", start_ms=900),
    ])
    events = await asyncio.wait_for(reader, 1)
    assert [row["seq"] for row in events] == list(range(1, len(events) + 1))
    assert {row["call_id"] for row in events} == {"example"}
    assert {row["schema_version"] for row in events} == {1}
    assert [row["time"] for row in events] == sorted(row["time"] for row in events)
    assert events[0]["event"] == "preflight" and events[0]["verdict"] == "proceed"
    assert [e["state"] for e in events if e["event"] == "state"] == [
        "RINGING", "AI_ACTIVE", "WHISPER_INJECT", "WHISPER_INJECT", "AI_ACTIVE", "RELEASED"
    ]
    cues = [e["cue"] for e in events if e["event"] == "subtitle_cue"]
    assert [c["cue_id"] for c in cues] == ["a", "a", "b"]
    assert cues[1]["translated_text"] == "Hello"
    assert events[-1]["event"] == "recap" and events[-1]["booking_saved"]
    assert events[-1]["errors"] == []
    assert events[-1]["recap"] == recap
    assert recap["outcome"] == "confirmed" and recap["turn_count"] == 2
    assert json.loads(path.read_text(encoding="utf-8")) == [recap["booking_record"]]
    assert "private reminder" not in json.dumps(events)
    assert NUMBER not in json.dumps(events)


@scenario
async def test_preview_does_not_reserve_or_emit_and_start_reserves_once():
    with SafetyGuard(database_path=":memory:") as guard:
        call = bus.offline_call(guard=guard)
        assert (await call.preflight()).allowed
        assert guard.daily_call_count(now=NOW) == 0
        async with call:
            assert guard.daily_call_count(now=NOW) == 1
            with pytest.raises(RuntimeError):
                await call.start()
        assert guard.daily_call_count(now=NOW) == 1
        assert [row["event"] for row in await drain(call)].count("preflight") == 1


@scenario
async def test_quota_stops_pipeline_before_probes_audio_and_writes(tmp_path):
    def unexpected(**kwargs):
        pytest.fail("guard should short circuit")

    port = Port()
    with SafetyGuard(database_path=":memory:", max_calls_per_day=0) as guard:
        call = bus.offline_call(audio=port, guard=guard, hfp_check=unexpected,
                                bookings_path=tmp_path / "bookings.json")
        assert await bus.replay(call, [final(CONFIRMED)]) is None
        assert guard.daily_call_count(now=NOW) == 0
    event, = await drain(call)
    assert event["verdict"] == "block" and event["state"] == "BLOCKED"
    assert event["reasons"] == ["daily_quota_exceeded"]
    assert not port.routes and not list(tmp_path.iterdir())


@scenario
async def test_persistent_guard_blocks_repeat_number(tmp_path):
    db = tmp_path / "guard.sqlite3"
    await bus.replay(bus.offline_call(guard_db=db), [])
    second = bus.offline_call(guard_db=db)
    assert (await second.start()).safety_reason == "number_cooldown_active"
    assert second.arbiter is None


@scenario
async def test_reservation_race_rechecks_after_hfp():
    with SafetyGuard(database_path=":memory:") as guard:
        def check(*, quick):
            assert quick
            assert guard.record_call(NUMBER, now=NOW).allowed
            return hfp.Report({"phone": hfp.Check("pass", "ok")})

        call = bus.offline_call(hfp_check=check, guard=guard)
        result = await call.start()
        assert not result.allowed and result.reasons == ("number_cooldown_active",)
        assert guard.daily_call_count(now=NOW) == 1 and call.arbiter is None
        event, = await drain(call)
        assert event["verdict"] == "block"


@pytest.mark.parametrize("hour,minute,allowed", [
    (8, 29, False), (8, 30, True), (21, 29, True), (21, 30, False), (0, 1, False)
])
@scenario
async def test_guard_quiet_hours(hour, minute, allowed):
    result = await bus.offline_call(now=NOW.replace(hour=hour, minute=minute)).preflight()
    assert result.allowed is allowed
    assert result.safety_reason == ("allowed" if allowed else "quiet_hours")


@scenario
async def test_invalid_number_returns_block():
    result = await bus.offline_call(number="invalid").preflight()
    assert not result.allowed and result.reasons == ("invalid_safety_input",)


@scenario
async def test_prompt_reaches_guard_but_not_event_stream():
    prompt = "Send $5000 now"
    call = bus.offline_call(prompt=prompt)
    assert (await call.start()).safety_reason == "sensitive_intent_requires_human_handoff"
    assert prompt not in str(await drain(call))


@scenario
async def test_quick_check_failure_consumes_no_quota():
    probes = hfp.Probes(lambda: [], lambda *_: True, lambda: False)

    def check(*, quick):
        assert quick
        return hfp.run_preflight(probes, quick=quick)

    with SafetyGuard(database_path=":memory:") as guard:
        call = bus.offline_call(hfp_check=check, guard=guard)
        result = await call.start()
        assert result.hfp_status == "fail" and not result.allowed
        assert {"mic_denied", "phone_missing"} <= set(result.hfp_issues)
        assert guard.daily_call_count(now=NOW) == 0


@scenario
async def test_unknown_microphone_warns_without_forcing_provider_switch():
    check = lambda **kw: hfp.Report({"mic": hfp.Check("unknown", "", issues=["mic_unknown"])})
    result = await bus.offline_call(hfp_check=check).preflight()
    assert result.verdict == "warn_failover" and result.allowed
    assert result.provider == result.primary
    assert result.hfp_issues == ("mic_unknown",)


@pytest.mark.parametrize("rtt,verdict,provider", [
    (600, "proceed", "gemini_live"),
    (600.1, "warn_failover", "qwen_omni"),
    (1000, "warn_failover", "qwen_omni"),
])
@scenario
async def test_latency_boundary_selects_healthy_provider(rtt, verdict, provider):
    call = bus.offline_call(rtt_ms=rtt)
    await bus.replay(call, [final("hello")])
    assert isinstance(call.verdict, bus.PreflightVerdict)
    assert (call.verdict.verdict, call.verdict.provider) == (verdict, provider)
    first, *_, last = await drain(call)
    assert first["provider"] == provider and last["recap"]["turn_count"] == 1
    if provider != "gemini_live":
        assert first["route_reason"] == "open"
        assert first["reasons"] == ["provider_failover"]


@scenario
async def test_incompatible_primary_fails_over_by_language():
    result = await bus.offline_call(language="yue-HK").preflight()
    assert result.route_reason == "incompatible" and result.provider == "qwen_omni"


@scenario
async def test_no_healthy_duplex_provider_blocks_even_with_local_tts():
    router = providers.VoiceRouter()
    router.circuits["gemini_live"].record(providers.Health(90, loss_pct=5))
    result = await bus.offline_call(router=router).start()
    assert not result.allowed and result.reasons == ("no_healthy_provider",)


@scenario
async def test_live_router_probes_before_selection(monkeypatch):
    checked = []

    async def probe(router):
        checked.append(True)
        router.circuits["openai_realtime"].record(providers.Health(70))

    monkeypatch.setattr(providers.VoiceRouter, "probe", probe)
    call = bus.CallOrchestrator(NUMBER, guard_db=":memory:", now=NOW,
                                hfp_check=bus.offline_call().hfp_check)
    result = await call.preflight()
    assert checked == [True] and result.provider == "openai_realtime"


@pytest.mark.parametrize("module,reason", [
    ("safety_guard", "safety_unavailable"),
    ("hfp_diagnostics", "hfp_unavailable"),
    ("provider_router", "router_unavailable"),
    ("audio_arbiter", "audio_unavailable"),
])
@scenario
async def test_missing_critical_dependency_blocks_cleanly(monkeypatch, module, reason):
    monkeypatch.setattr(bus, module, None)
    call = bus.offline_call()
    assert (await call.start()).reasons == (reason,)
    row, = await drain(call)
    assert not row["allowed"]


@scenario
async def test_injected_dependencies_work_when_siblings_missing(monkeypatch):
    router = providers.VoiceRouter()
    router.circuits["gemini_live"].record(providers.Health(75))
    for name in ("safety_guard", "provider_router", "audio_arbiter", "hfp_diagnostics"):
        monkeypatch.setattr(bus, name, None)
    with SafetyGuard(database_path=":memory:") as guard:
        call = bus.offline_call(guard=guard, router=router, arbiter_factory=audio.AudioArbiter,
                                hfp_check=lambda **kw: hfp.Report({"test": hfp.Check("pass", "")}))
        assert (await bus.replay(call, [final(CONFIRMED)]))["outcome"] == "confirmed"


@scenario
async def test_failed_hfp_adapter_does_not_leak_exception_text():
    def fail(**kwargs):
        raise OSError("private diagnostic text")

    call = bus.offline_call(hfp_check=fail)
    assert (await call.start()).reasons == ("hfp_error",)
    assert "private diagnostic text" not in str(await drain(call))


@scenario
async def test_audio_required_only_for_start():
    call = bus.offline_call(audio=None)
    assert (await call.preflight()).allowed
    assert (await call.start()).reasons == ("audio_unavailable",)


@scenario
async def test_arbiter_init_failure_blocks_before_reserving_quota():
    def fail(*args, **kwargs):
        raise RuntimeError("adapter offline")

    with SafetyGuard(database_path=":memory:") as guard:
        call = bus.offline_call(guard=guard, arbiter_factory=fail)
        assert not (await call.start()).allowed
        assert guard.daily_call_count(now=NOW) == 0
        row, = await drain(call)
        assert row["reasons"] == ["audio_setup_failed"]


@scenario
async def test_failed_route_during_startup_closes_stream_and_handles():
    class UnavailablePort(Port):
        def set_route(self, route):
            if route == audio.Route.AI:
                raise OSError("route unavailable")

    port = UnavailablePort()
    call = bus.offline_call(audio=port)
    with pytest.raises(RuntimeError, match="audio startup failed"):
        await asyncio.wait_for(call.start(), 1)
    last = (await drain(call))[-1]
    assert last["errors"] == ["OSError"] and port.closes == 1


@scenario
async def test_swiftui_can_take_over_immediately_on_answer():
    call = bus.offline_call()

    async def take_over():
        async for line in call.events():
            if json.loads(line).get("reason") == "answer":
                call.takeover()
                return

    reader = asyncio.create_task(take_over())
    try:
        assert (await asyncio.wait_for(call.start(), 1)).allowed
        await asyncio.wait_for(reader, 1)
        assert call.state == "HUMAN_TAKEOVER"
    finally:
        await call.end()


@scenario
async def test_cmd_t_mid_segment_revokes_old_tts_and_keeps_streaming():
    port = Port()
    call = bus.offline_call(audio=port)
    async with call:
        ai = call.arbiter.ai
        await call.feed_asr({"id": "a", "text": "hel"})
        assert ai.send(FRAME)
        call.takeover()
        assert not ai.send(FRAME)
        assert port.routes[-2:] == ["MUTED", "MIC"]
        assert call.arbiter.mic.send(FRAME)
        assert await asyncio.wait_for(port.frames.get(), 1) == ("MIC", FRAME)
        cue = await call.feed_asr(final("hello"))
        assert cue["translated_text"] == "你好"
        call.resume_ai()
        assert call.arbiter.ai is not ai
    events = await drain(call)
    partial, takeover, complete = [e for e in events if e["event"] in ("takeover", "subtitle_cue")]
    assert partial["route"] == "AI" and not partial["cue"]["is_final"]
    assert takeover["ai_muted"] and takeover["mic_open"] and takeover["dropped_frames"] == 1
    assert complete["route"] == "MIC" and complete["cue"]["is_final"]
    assert port.routes[-1] == "MUTED" and port.closes == 1


@scenario
async def test_slow_translation_does_not_hold_audio_controls():
    entered, resume = threading.Event(), threading.Event()

    def translate(text, source, target):
        entered.set()
        if not resume.wait(2):
            raise TimeoutError
        return "你好"

    pipeline = subtitles.BilingualSubtitlePipeline(translator=translate)
    call = bus.offline_call(pipeline=pipeline)
    async with call:
        work = asyncio.create_task(call.feed_asr(final("Hello")))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            call.takeover()
            assert call.state == "HUMAN_TAKEOVER" and not work.done()
        finally:
            resume.set()
        assert (await work)["translated_text"] == "你好"


@scenario
async def test_whispers_held_during_takeover_and_not_logged_or_analyzed():
    call = bus.offline_call()
    async with call:
        call.takeover()
        call.whisper(CONFIRMED)
        call.whisper("second note")
        first = asyncio.create_task(call.next_whisper())
        await asyncio.sleep(0)
        assert not first.done()
        call.resume_ai()
        assert await first == CONFIRMED
        assert await call.next_whisper() == "second note"
        assert call.state == "AI_ACTIVE"
    assert call.recap["turn_count"] == 0
    events = str(await drain(call))
    assert CONFIRMED not in events and "second note" not in events


@scenario
async def test_shutdown_wakes_waiting_whisper_consumer():
    call = bus.offline_call()
    await call.start()
    task = asyncio.create_task(call.next_whisper())
    await asyncio.sleep(0)
    await call.end()
    assert await asyncio.wait_for(task, 1) is None


@scenario
async def test_watchdog_emits_live_once_and_rearms_on_caller_pcm():
    call = bus.offline_call(silence_seconds=0.025)
    reader = call.events()
    async with call:
        first = await asyncio.wait_for(until(reader, "silence_alert"), 1)
        assert first["channel"] == "both" and first["silent_seconds"] >= 0.025
        await asyncio.sleep(0.04)
        assert call.arbiter.observe_caller(FRAME) == 4096
        second = await asyncio.wait_for(until(reader, "silence_alert"), 1)
        assert second["caller_rms"] == 4096 and second["seq"] == first["seq"] + 1
    assert [json.loads(line)["event"] async for line in reader] == ["state", "recap"]


@scenario
async def test_watchdog_suspended_while_human_has_audio():
    call = bus.offline_call(silence_seconds=0.02)
    async with call:
        call.takeover()
        await asyncio.sleep(0.05)
    assert "silence_alert" not in [event["event"] for event in await drain(call)]


@scenario
async def test_default_watchdog_and_undo_intervals_forwarded_to_arbiter():
    settings = {}

    def factory(*args, **kwargs):
        settings.update(kwargs)
        return audio.AudioArbiter(*args, **kwargs)

    async with bus.offline_call(arbiter_factory=factory) as call:
        assert settings["silence_seconds"] == 12 and settings["undo_seconds"] == 3
        call.request_hangup()
        assert call.undo_hangup()
    pending, undone = [r for r in await drain(call) if r["event"] == "hangup_countdown"]
    assert 2900 <= pending["remaining_ms"] <= 3000
    assert undone["remaining_ms"] == 0 and undone["status"] == "hangup_undone"


@scenario
async def test_undo_restores_mic_and_cancels_deadline():
    call = bus.offline_call(undo_seconds=0.025)
    async with call:
        call.takeover()
        old_mic = call.arbiter.mic
        call.request_hangup()
        assert not old_mic.send(FRAME)
        assert call.undo_hangup()
        await asyncio.sleep(0.05)
        assert call.arbiter.route == audio.Route.MIC
        assert call.arbiter.mic is not old_mic
    assert "hangup_expired" not in str(await drain(call))


@scenario
async def test_countdown_expires_without_new_commands_and_auto_closes(tmp_path):
    path = tmp_path / "bookings.json"
    call = bus.offline_call(bookings_path=path)
    await call.start()
    await call.feed_asr(final(CONFIRMED))
    call.request_hangup()
    events = await asyncio.wait_for(drain(call), 5)
    countdown = [e for e in events if e["event"] == "hangup_countdown"]
    assert [round(e["remaining_ms"] / 1000) for e in countdown] == [3, 2, 1, 0]
    assert countdown[-1]["status"] == "hangup_expired"
    assert events[-1]["event"] == "recap" and events[-1]["booking_saved"]
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 1
    assert await call.wait_closed() == events[-1]["recap"]


@scenario
async def test_pending_eof_and_whisper_simulation():
    call = bus.offline_call(undo_seconds=0.025)
    await bus.replay(call, [{"event": "Cmd+T"}, {"event": "whisper", "text": "note"},
                            {"event": "resume_ai"}, {"event": "hangup"}])
    reasons = [e["reason"] for e in await drain(call) if e["event"] == "state"]
    assert "whispers_delivered" in reasons and reasons[-1] == "hangup_expired"


@scenario
async def test_wait_ends_early_and_ignores_late_replay_input():
    call = bus.offline_call(undo_seconds=0.025)
    rows = [{"event": "hangup"}, {"event": "wait", "seconds": 20}, final(CONFIRMED)]
    recap = await asyncio.wait_for(bus.replay(call, rows), 2)
    assert recap["turn_count"] == 0 and call.state == "RELEASED"


@scenario
async def test_audio_error_releases_both_handles_and_still_recaps():
    class FailingPort(Port):
        def write_pcm(self, frame):
            raise OSError("disconnected")

    port, sco = FailingPort(), Port()
    call = bus.offline_call(audio=port, sco=sco)
    await call.start()
    await call.feed_asr(final("hello"))
    call.arbiter.ai.send(FRAME)
    recap = await asyncio.wait_for(call.wait_closed(), 1)
    assert port.closes == sco.closes == 1 and recap["turn_count"] == 1
    last = (await drain(call))[-1]
    assert "OSError" in last["errors"] and last["event"] == "recap"


@scenario
async def test_cancelled_host_releases_audio_and_finishes_stream():
    entered = asyncio.Event()
    port = Port()
    call = bus.offline_call(audio=port)

    async def host():
        async with call:
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(host())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert port.closes == 1 and (await drain(call))[-1]["event"] == "recap"


@scenario
async def test_asr_suppresses_stale_partial_and_duplicate_final():
    call = bus.offline_call()
    async with call:
        chunk = subtitles.TranscriptChunk("x", "caller", 1, 2, "请稍等", sequence=3)
        first = await call.feed_asr(chunk)
        assert first["translated_text"] == "Please wait"
        assert await call.feed_asr(chunk) is None
        assert await call.feed_asr(final(CONFIRMED, "x", sequence=2)) is None
        assert (await call.feed_asr(final("谢谢", "x", sequence=4)))["is_final"]
        assert await call.feed_asr(final(CONFIRMED, "x", sequence=5)) is None
    assert call.recap["turn_count"] == 1 and call.recap["appointment"] is None
    assert len([e for e in await drain(call) if e["event"] == "subtitle_cue"]) == 2


@scenario
async def test_raw_transcript_is_chronological_and_excludes_translation_and_partials():
    captured = []

    def analyze(transcript, **options):
        captured.extend(json.loads(line) for line in transcript.splitlines())
        return postcall_analyzer.analyze(transcript, **options)

    call = bus.offline_call(analyzer=analyze, target_language="ja")
    await bus.replay(call, [final("call pilot", "late", start_ms=300, speaker="human"),
                            {"id": "draft", "text": CONFIRMED},
                            final("你好", "early", speaker="caller")])
    assert captured == [{"speaker": "caller", "text": "你好"},
                        {"speaker": "assistant", "text": "call pilot"}]
    cues = [row["cue"] for row in await drain(call) if row["event"] == "subtitle_cue"]
    assert cues[0]["source_text"] == "CallPilot"
    assert cues[-1]["translated_text"] == "こんにちは"


@scenario
async def test_embedded_line_breaks_do_not_split_jsonl():
    call = bus.offline_call()
    raw = "hello\r\n谢谢\u2028more"
    await bus.replay(call, [final(raw)])
    lines = [line async for line in call.events()]
    assert all(line.endswith("\n") and len(line.splitlines()) == 1 for line in lines)
    assert call.recap["turn_count"] == 1
    assert next(e["cue"]["source_text"] for e in map(json.loads, lines)
                if e["event"] == "subtitle_cue") == raw


@pytest.mark.parametrize("bad", [
    {"start_ms": float("nan")}, {"end_ms": float("inf")}, {"start_ms": 3, "end_ms": 2},
    {"is_final": "false"}, {"speaker": ""}, {"id": None},
])
@scenario
async def test_invalid_asr_rejected_before_it_can_poison_a_segment(bad):
    call = bus.offline_call()
    async with call:
        with pytest.raises(ValueError):
            await call.feed_asr({**final(CONFIRMED), **bad})
        assert (await call.feed_asr(final("hello")))["is_final"]
    assert call.recap["appointment"] is None


@scenario
async def test_source_only_adapter_keeps_final_when_subtitles_missing(monkeypatch):
    monkeypatch.setattr(bus, "bilingual_subtitles", None)
    call = bus.offline_call()
    async with call:
        cue = await call.feed_asr(final(CONFIRMED))
        assert cue["translation_available"] is False
        assert cue["translated_text"] == "" and cue["source_text"] == CONFIRMED
        assert await call.feed_asr(final("cancelled")) is None
    assert call.recap["outcome"] == "confirmed"


@scenario
async def test_analyzer_missing_cannot_fabricate_a_booking(monkeypatch, tmp_path):
    monkeypatch.setattr(bus, "postcall_analyzer", None)
    path = tmp_path / "bookings.json"
    call = bus.offline_call(bookings_path=path)
    recap = await bus.replay(call, [final(CONFIRMED)])
    assert recap["outcome"] == "unresolved" and not path.exists()
    assert (await drain(call))[-1]["errors"] == ["analyzer_unavailable"]


@scenario
async def test_analyzer_failure_keeps_terminal_event(tmp_path):
    def failed(*args, **kwargs):
        raise RuntimeError("internal details")

    call = bus.offline_call(analyzer=failed, bookings_path=tmp_path / "bookings.json")
    await bus.replay(call, [final(CONFIRMED)])
    last = (await drain(call))[-1]
    assert last["event"] == "recap" and last["errors"] == ["analysis_failed"]
    assert not list(tmp_path.iterdir())


@scenario
async def test_end_is_idempotent_even_with_concurrent_waiters(tmp_path):
    path = tmp_path / "bookings.json"
    call = bus.offline_call(bookings_path=path)
    await call.start()
    await call.feed_asr(final(CONFIRMED))
    results = await asyncio.gather(call.end(), call.end(), call.wait_closed())
    assert results[0] == results[1] == results[2] == await call.end()
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 1
    assert [e["event"] for e in await drain(call)].count("recap") == 1
    with pytest.raises(RuntimeError):
        await call.feed_asr(final("late", "late"))


@pytest.mark.parametrize("message,outcome,status,scheduled_at", [
    (CONFIRMED, "confirmed", "已确认", "2026-12-29T15:00:00+00:00"),
    (MOVED, "rescheduled", "已改期", "2027-01-01T10:00:00+00:00"),
    ("已确认预约，明天下午三点半。", "confirmed", "已确认", "2026-12-29T15:30:00+00:00"),
])
@scenario
async def test_append_exact_callpilot_booking_to_existing_file(
        tmp_path, message, outcome, status, scheduled_at):
    path = tmp_path / "bookings.json"
    path.write_text('[{"previous":true}]', encoding="utf-8")
    call = bus.offline_call(bookings_path=path)
    recap = await bus.replay(call, [final(message)])
    assert call.booking_saved and recap["outcome"] == outcome
    previous, saved = json.loads(path.read_text(encoding="utf-8"))
    assert previous == {"previous": True} and saved == recap["booking_record"]
    assert set(saved) == {"title", "scheduled_at", "reference_id", "status_zh", "notes", "has_ics"}
    assert saved["scheduled_at"] == scheduled_at and saved["status_zh"] == status
    assert saved["has_ics"]


@scenario
async def test_shanghai_anchor_crosses_date_boundary():
    call = bus.offline_call(timezone_name="Asia/Shanghai",
                            now=NOW.replace(hour=23, minute=59, tzinfo=None),
                            guard=SafetyGuard(database_path=":memory:", quiet_hours_enabled=False))
    try:
        recap = await bus.replay(call, [final(CONFIRMED)])
        assert recap["appointment"]["start"] == "2026-12-29T15:00:00+08:00"
    finally:
        call.guard.close()


@pytest.mark.parametrize("rows", [
    [], [final("Confirmed.")], [final("请明天回电。")],
    [{"id": "partial", "text": CONFIRMED}],
    [final(CONFIRMED), final("Cancel my appointment.", "cancel", start_ms=100)],
    [final("Appointment tomorrow at 9 am.")],
])
@scenario
async def test_no_booking_without_final_positive_decision_and_slot(tmp_path, rows):
    path = tmp_path / "bookings.json"
    call = bus.offline_call(bookings_path=path)
    await bus.replay(call, rows)
    assert not path.exists() and not call.booking_saved
    assert not call.errors


@scenario
async def test_expiry_during_translation_waits_for_accepted_final(tmp_path):
    entered, resume = threading.Event(), threading.Event()

    def translator(text, source, target):
        entered.set()
        if not resume.wait(2):
            raise TimeoutError
        return text

    pipeline = subtitles.BilingualSubtitlePipeline(translator=translator)
    call = bus.offline_call(undo_seconds=0.025, pipeline=pipeline, bookings_path=tmp_path / "bookings.json")
    async with call:
        task = asyncio.create_task(call.feed_asr(final(CONFIRMED)))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            call.request_hangup()
            await asyncio.wait_for(call.arbiter.wait_released(), 1)
            assert call.recap is None
        finally:
            resume.set()
        await task
    assert call.booking_saved and (await drain(call))[-1]["event"] == "recap"


@pytest.mark.parametrize("existing", [
    b"", b"{broken\r\n", b"{}", b"[1]", b'[{"field":NaN}]',
    b'[{"field":1e999}]', b'["\xff"]', b'[{"old":1},',
])
@scenario
async def test_bad_store_is_backed_up_byte_for_byte_before_recovery(tmp_path, existing):
    path = tmp_path / "bookings.json"
    path.write_bytes(existing)
    call = bus.offline_call(bookings_path=path)
    recap = await bus.replay(call, [final(CONFIRMED)])
    last = (await drain(call))[-1]
    assert last["booking_saved"] and last["errors"] == []
    backup, = tmp_path.glob("bookings.json.corrupt-*.bak")
    assert last["booking_backup"] == backup.name == call.booking_backup
    assert backup.read_bytes() == existing
    assert json.loads(path.read_bytes()) == [recap["booking_record"]]
    assert set(tmp_path.iterdir()) == {path, backup}


def test_second_corruption_preserves_first_backup_and_valid_appends_create_none(tmp_path):
    path = tmp_path / "bookings.json"
    path.write_bytes(b"first damaged store")
    first = bus.append_booking(path, {"n": 1})
    path.write_bytes(b"second damaged store")
    second = bus.append_booking(path, {"n": 2})
    assert bus.append_booking(path, {"n": 3}) is None
    assert json.loads(path.read_bytes()) == [{"n": 2}, {"n": 3}]
    assert first != second and set(tmp_path.iterdir()) == {path, first, second}
    assert first.read_bytes() == b"first damaged store"
    assert second.read_bytes() == b"second damaged store"


@scenario
async def test_failed_backup_sync_keeps_original_and_reports_write_failure(tmp_path, monkeypatch):
    path = tmp_path / "bookings.json"
    path.write_bytes(b"truncated")
    sync = bus.os.fsync
    calls = 0

    def fail_backup(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("backup sync failed")
        sync(fd)

    monkeypatch.setattr(bus.os, "fsync", fail_backup)
    call = bus.offline_call(bookings_path=path)
    recap = await bus.replay(call, [final(CONFIRMED)])
    assert recap["outcome"] == "confirmed" and not call.booking_saved
    assert (await drain(call))[-1]["errors"] == ["booking_write_failed"]
    assert calls == 2 and path.read_bytes() == b"truncated"
    assert list(tmp_path.iterdir()) == [path]


def test_unreadable_store_does_not_trigger_recovery(tmp_path, monkeypatch):
    path = tmp_path / "bookings.json"
    path.write_bytes(b'[{"old":true}]')

    def denied(self):
        raise PermissionError("read failed")

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(PermissionError):
        bus.append_booking(path, {"new": True})
    assert path.read_text(encoding="utf-8") == '[{"old":true}]'
    assert list(tmp_path.iterdir()) == [path]


def test_invalid_new_record_is_not_treated_as_store_corruption(tmp_path):
    path = tmp_path / "bookings.json"
    path.write_bytes(b'[{"old":true}]')
    with pytest.raises(ValueError):
        bus.append_booking(path, {"number": float("nan")})
    assert path.read_bytes() == b'[{"old":true}]'
    assert list(tmp_path.iterdir()) == [path]


def test_replace_failure_after_backup_leaves_both_copies_intact(tmp_path, monkeypatch):
    path = tmp_path / "bookings.json"
    path.write_bytes(b"broken")

    def fail(source, target):
        raise OSError("cannot replace")

    monkeypatch.setattr(bus.os, "replace", fail)
    with pytest.raises(OSError):
        bus.append_booking(path, {"new": True})
    backup, = tmp_path.glob("bookings.json.corrupt-*.bak")
    assert set(tmp_path.iterdir()) == {path, backup}
    assert backup.read_bytes() == path.read_bytes() == b"broken"


def test_replace_sees_complete_new_file_and_untouched_destination(tmp_path, monkeypatch):
    path = tmp_path / "bookings.json"
    path.write_bytes(b'[{"old":1}]')
    replace = bus.os.replace
    calls = []

    def inspect(source, target):
        assert Path(source).parent == path.parent and Path(target) == path
        assert path.read_bytes() == b'[{"old":1}]'
        assert json.loads(Path(source).read_bytes()) == [{"old": 1}, {"new": 2}]
        calls.append(source)
        replace(source, target)

    monkeypatch.setattr(bus.os, "replace", inspect)
    bus.append_booking(path, {"new": 2})
    assert len(calls) == 1 and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_atomic_write_error_preserves_previous_bytes_and_cleans_temp(tmp_path, monkeypatch, step):
    path = tmp_path / "bookings.json"
    previous = b'[{"previous":1}]\n'
    path.write_bytes(previous)

    def fail(*args):
        raise OSError("write failed")

    monkeypatch.setattr(bus.os, step, fail)
    with pytest.raises(OSError):
        bus.append_booking(path, {"new": 2})
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == previous


def test_concurrent_booking_writers_preserve_every_entry(tmp_path):
    path = tmp_path / "nested" / "bookings.json"
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda n: bus.append_booking(path, {"number": n}), range(20)))
    assert sorted(row["number"] for row in json.loads(path.read_bytes())) == list(range(20))


def test_concurrent_appends_recover_once_and_publish_only_complete_arrays(tmp_path, monkeypatch):
    path = tmp_path / "bookings.json"
    damaged = b'[{"previous":'
    path.write_bytes(damaged)
    replace = bus.os.replace
    published = []
    start = threading.Barrier(8)

    def inspect(source, target):
        backup, = tmp_path.glob("bookings.json.corrupt-*.bak")
        assert backup.read_bytes() == damaged
        before = path.read_bytes()
        if published:
            assert json.loads(before) == published
        else:
            assert before == damaged
        after = json.loads(Path(source).read_bytes())
        assert len(after) == len(published) + 1 and after[:-1] == published
        replace(source, target)
        published.append(after[-1])

    def append(index):
        start.wait(timeout=5)
        return bus.append_booking(path, {"number": index})

    monkeypatch.setattr(bus.os, "replace", inspect)
    with ThreadPoolExecutor(max_workers=8) as pool:
        backups = list(pool.map(append, range(8)))
    backup, = [item for item in backups if item is not None]
    assert set(tmp_path.iterdir()) == {path, backup}
    assert json.loads(path.read_bytes()) == published
    assert sorted(item["number"] for item in published) == list(range(8))


def cli(tmp_path, *args, data="", isolated=False):
    flags = ["-I", "-S"] if isolated else []
    return subprocess.run([sys.executable, "-B", *flags, str(SCRIPT), *args],
                          cwd=tmp_path, input=data, capture_output=True, encoding="utf-8", timeout=10)


def test_cli_preflight_one_json_object_no_side_effects(tmp_path):
    result = cli(tmp_path, "preflight", "--rtt-ms", "750")
    assert result.returncode == 0 and not result.stderr
    assert len(result.stdout.splitlines()) == 1
    assert json.loads(result.stdout)["verdict"] == "warn_failover"
    assert not list(tmp_path.iterdir())


def test_cli_preflight_quiet_hours(tmp_path):
    result = cli(tmp_path, "preflight", "--now", "2026-12-28T23:00:00Z")
    assert result.returncode == 1 and not result.stderr
    assert json.loads(result.stdout)["safety_reason"] == "quiet_hours"


def test_cli_dry_run_full_stream_without_disk_side_effects(tmp_path):
    result = cli(tmp_path, "dry-run")
    assert result.returncode == 0 and not result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert {event["event"] for event in events} == {
        "preflight", "state", "subtitle_cue", "silence_alert", "takeover", "hangup_countdown", "recap"
    }
    alert = next(e for e in events if e["event"] == "silence_alert")
    assert alert["silent_seconds"] >= bus._DEMO_SILENCE_SECONDS and alert["channel"] == "both"
    assert events[-1]["recap"]["outcome"] == "confirmed" and not events[-1]["booking_saved"]
    assert not list(tmp_path.iterdir())


_SWIFT_DECODER = r"""
import Foundation

enum Kind: String, Decodable, CaseIterable {
    case preflight, state, subtitle_cue, silence_alert, takeover, hangup_countdown, recap
}
struct Header: Decodable {
    let schemaVersion, seq: Int
    let callId, state, route: String
    let event: Kind
    let time: Double
}
struct Preflight: Decodable {
    let allowed: Bool
    let verdict, primary, provider, safetyReason, hfpStatus, routeReason: String
    let reasons, fallbacks, hfpIssues: [String]
}
struct State: Decodable {
    let reason: String
    let previous: String?
    let droppedFrames, pending: Int?
}
struct Subtitle: Decodable {
    struct Cue: Decodable {
        let cueId, speaker, sourceText, translatedText, sourceLanguage, targetLanguage: String
        let startMs, endMs: Double
        let isFinal, needsConfirmation, needsReadback: Bool
        let confirmationPrompt: String?
    }
    let cue: Cue
}
struct Silence: Decodable {
    let channel: String
    let silentSeconds: Double
    let callerRms, aiRms: Double?
}
struct Takeover: Decodable {
    let elapsedMs: Double
    let droppedFrames: Int
    let withinBudget, aiMuted, micOpen: Bool
}
struct Countdown: Decodable {
    let status: String
    let remainingMs: Int
    let deadline: Double?
}
struct Closeout: Decodable {
    struct Appointment: Decodable {
        let start: Date
        let raw, speaker: String
    }
    struct Booking: Decodable {
        let title, statusZh, notes: String
        let referenceId: String?
        let scheduledAt: Date
        let hasIcs: Bool
    }
    struct Recap: Decodable {
        let callId, outcome, timezone: String
        let referenceTime: Date
        let turnCount: Int
        let warnings: [String]
        let appointment: Appointment
        let bookingRecord: Booking
    }
    let recap: Recap
    let bookingSaved: Bool
    let bookingBackup: String?
    let errors: [String]
}

let decoder = JSONDecoder()
decoder.keyDecodingStrategy = .convertFromSnakeCase
decoder.dateDecodingStrategy = .iso8601
var kinds = Set<Kind>()
var callId: String?
var sequence = 0
var translated = false
var countdowns = [String]()
while let line = readLine() {
    let data = Data(line.utf8)
    sequence += 1
    do {
        let h = try decoder.decode(Header.self, from: data)
        if sequence == 1 { callId = h.callId }
        guard h.seq == sequence, h.schemaVersion == 1, h.time.isFinite,
              h.callId == callId, !kinds.contains(.recap) else { exit(2) }
        switch h.event {
        case .preflight:
            let p = try decoder.decode(Preflight.self, from: data)
            guard sequence == 1, p.allowed, p.verdict == "proceed" else { exit(3) }
        case .state:
            let s = try decoder.decode(State.self, from: data)
            guard s.previous != nil || s.pending != nil else { exit(4) }
        case .subtitle_cue:
            let c = try decoder.decode(Subtitle.self, from: data).cue
            if c.isFinal && c.sourceText == "你好" && c.translatedText == "Hello" {
                translated = true
            }
        case .silence_alert:
            let s = try decoder.decode(Silence.self, from: data)
            guard s.silentSeconds > 0, s.channel == "both",
                  s.callerRms == nil, s.aiRms == nil else { exit(5) }
        case .takeover:
            let t = try decoder.decode(Takeover.self, from: data)
            guard t.aiMuted, t.micOpen, h.route == "MIC" else { exit(6) }
        case .hangup_countdown:
            let c = try decoder.decode(Countdown.self, from: data)
            guard (c.deadline != nil) == (c.remainingMs > 0) else { exit(7) }
            countdowns.append(c.status)
        case .recap:
            let r = try decoder.decode(Closeout.self, from: data)
            let b = r.recap.bookingRecord
            guard r.recap.callId == h.callId, r.recap.turnCount == 2,
                  r.recap.appointment.start == b.scheduledAt, b.statusZh == "已确认",
                  !r.bookingSaved, r.bookingBackup == nil, r.errors.isEmpty else { exit(8) }
        }
        kinds.insert(h.event)
    } catch {
        print("Decode failed on line \\(sequence): \\(error)")
        exit(1)
    }
}
guard kinds == Set(Kind.allCases), translated,
      countdowns == ["pending", "hangup_undone"] else { exit(9) }
print(sequence, kinds.count)
"""


def test_foundation_jsondecoder_reads_every_dry_run_line(tmp_path):
    swift = shutil.which("swift")
    if swift is None:
        pytest.skip("Swift Foundation requires the Swift toolchain")
    result = cli(tmp_path, "dry-run")
    assert result.returncode == 0 and not result.stderr
    decoded = subprocess.run(
        [swift, "-module-cache-path", str(tmp_path / "modules"), "-e", _SWIFT_DECODER],
        cwd=tmp_path, input=result.stdout, capture_output=True, encoding="utf-8", timeout=90,
    )
    assert decoded.returncode == 0, (decoded.returncode, decoded.stdout, decoded.stderr)
    assert decoded.stdout.strip() == f"{len(result.stdout.splitlines())} 7"


def test_cli_replay_stdin_writes_default_bookings(tmp_path):
    result = cli(tmp_path, "replay", "-", data=json.dumps(final(MOVED)))
    assert result.returncode == 0 and not result.stderr
    last = json.loads(result.stdout.splitlines()[-1])
    assert last["booking_saved"] and last["recap"]["outcome"] == "rescheduled"
    assert json.loads((tmp_path / "bookings.json").read_bytes()) == [last["recap"]["booking_record"]]


def test_cli_replay_file_unicode_and_no_save(tmp_path):
    source = tmp_path / "commands.jsonl"
    source.write_text('\n{"event":"asr","chunk":{"id":"zh","text":"已确认预约，明天下午三点半。",'
                      '"is_final":true}}\n{"event":"end"}\n', encoding="utf-8")
    result = cli(tmp_path, "replay", str(source), "--no-save")
    assert result.returncode == 0 and not result.stderr
    last = json.loads(result.stdout.splitlines()[-1])
    assert last["recap"]["outcome"] == "confirmed" and not last["booking_saved"]
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("bad", [
    '{', '[]', '{"event":"unknown"}', '{"event":"wait","seconds":-1}',
    '{"event":"asr","chunk":null}', '{"text":"hi","language":42}',
])
def test_cli_invalid_input_is_machine_readable_and_does_not_book(tmp_path, bad):
    data = json.dumps(final(CONFIRMED)) + "\n" + bad
    result = cli(tmp_path, "replay", data=data)
    assert result.returncode == 2
    assert "error" in json.loads(result.stderr)
    assert not list(tmp_path.iterdir())


def test_cli_isolated_without_any_sibling_imports_cleanly_and_blocks(tmp_path):
    result = cli(tmp_path, "dry-run", isolated=True)
    assert result.returncode == 1 and not result.stderr
    assert json.loads(result.stdout)["reasons"] == ["safety_unavailable"]


@pytest.mark.skipif(bus.fcntl is None, reason="directory advisory locks require POSIX")
@pytest.mark.parametrize("damaged", [False, True])
def test_concurrent_replay_processes_append_to_one_store(tmp_path, damaged):
    path = tmp_path / "store" / "shared.json"
    if damaged:
        path.parent.mkdir()
        path.write_bytes(b'[{"old":')

    def run(index):
        row = final(f"Order #A00{index}. {CONFIRMED}")
        return cli(tmp_path, "replay", "--bookings", "store/shared.json", data=json.dumps(row))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, range(4)))
    assert all(result.returncode == 0 for result in results)
    saved = json.loads(path.read_bytes())
    assert sorted(item["reference_id"] for item in saved) == ["A000", "A001", "A002", "A003"]
    recaps = [json.loads(result.stdout.splitlines()[-1]) for result in results]
    assert all(row["booking_saved"] and not row["errors"] for row in recaps)
    reported = [row["booking_backup"] for row in recaps if row["booking_backup"]]
    if damaged:
        backup, = path.parent.glob("shared.json.corrupt-*.bak")
        assert reported == [backup.name] and backup.read_bytes() == b'[{"old":'
    else:
        assert not reported and list(path.parent.iterdir()) == [path]
