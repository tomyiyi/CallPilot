"""Deterministic tests. No socket, credentials, pytest plugins or vendor SDK required."""

import asyncio
import io
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import pytest

import provider_router as pr
from provider_router import CircuitBreaker, CircuitState, Grade, Health, VoiceRouter


GEMINI = "gemini_live"
OPENAI = "openai_realtime"
QWEN = "qwen_omni"
DOUBAO = "doubao_realtime"
LOCAL = "edge_tts_local"


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def router(clock):
    router = VoiceRouter(clock=clock)
    for name, rtt in [(GEMINI, 390), (OPENAI, 35), (QWEN, 120), (DOUBAO, 90)]:
        router.circuits[name].record(Health(rtt))
    return router


@pytest.mark.parametrize("ms,loss,grade", [
    (0, 0, "FAST"), (199.99, 4.99, "FAST"), (200, 0, "NORMAL"),
    (500, 0, "NORMAL"), (501, 0, "NORMAL"), (600, 0, "NORMAL"),
    (600.001, 0, "DEGRADED"), (10, 5, "DEGRADED"), (10, 100, "DEGRADED"),
    (None, 0, "DEGRADED"),
])
def test_badge_thresholds(ms, loss, grade):
    assert Health(ms, loss).grade.value == grade


@pytest.mark.parametrize("ms,loss", [
    (-1, 0), (True, 0), ("100", 0), (float("nan"), 0), (float("inf"), 0),
    (80, -0.1), (80, float("nan")), (80, 101), (None, -1),
])
def test_invalid_measurements_are_rejected(ms, loss):
    with pytest.raises(ValueError):
        Health(ms, loss)


def test_jitter_spike_does_not_dominate_a_check():
    assert pr.summarize([105, 1050, 100, 97, 110]) == Health(105)


def test_sustained_jitter_over_cutoff_is_degraded():
    assert pr.summarize([100, 900, 720, 320, 680]).grade == Grade.DEGRADED


def test_partial_loss_at_five_percent():
    result = pr.summarize([88] * 19 + [None])
    assert result == Health(88, 5)
    assert result.grade == Grade.DEGRADED


def test_partial_loss_below_five_percent():
    result = pr.summarize([88] * 20 + [None])
    assert result.loss_pct == pytest.approx(100 / 21)
    assert result.grade == Grade.FAST


def test_loss_burst_with_measured_loss():
    result = pr.summarize([Health(110, 0), Health(100, 15), Health(90, 0)])
    assert result == Health(100, 5)
    assert result.grade == Grade.DEGRADED


def test_all_misses_have_no_rtt():
    assert pr.summarize([None, None]).rtt_ms is None
    assert pr.summarize([None, None]).loss_pct == 100


def test_empty_check_is_invalid():
    with pytest.raises(ValueError):
        pr.summarize([])


def test_pluggable_prober_and_mixed_network_failures():
    prober = AsyncMock(side_effect=[81, OSError(), EOFError(), asyncio.TimeoutError(), 85])
    health = asyncio.run(pr.probe_endpoint("mock", prober=prober, samples=5))
    assert health == Health(83, 60)
    assert prober.await_count == 5
    prober.assert_awaited_with("mock")


def test_timeout_cancels_blocked_probe():
    cancelled = []

    async def blocked(endpoint):
        try:
            await asyncio.Future()
        finally:
            cancelled.append(endpoint)

    health = asyncio.run(pr.probe_endpoint("mock", prober=blocked, samples=1, timeout=0.01))
    assert health == Health(None)
    assert cancelled == ["mock"]


def test_prober_programming_error_propagates():
    with pytest.raises(RuntimeError, match="bug"):
        asyncio.run(pr.probe_endpoint("mock", prober=AsyncMock(side_effect=RuntimeError("bug"))))


@pytest.mark.parametrize("samples,timeout", [(0, 1), (2.5, 1), (1, 0), (1, float("inf"))])
def test_reject_invalid_probe_options(samples, timeout):
    with pytest.raises(ValueError):
        asyncio.run(pr.probe_endpoint("mock", samples=samples, timeout=timeout))


@pytest.fixture
def transport(monkeypatch):
    reader = AsyncMock()
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    connect = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(pr.asyncio, "open_connection", connect)
    return connect, reader, writer


def test_tcp_connect_measures_elapsed_ms_and_closes(transport, monkeypatch):
    connect, _, writer = transport
    monkeypatch.setattr(pr.time, "perf_counter", Mock(side_effect=[1, 1.125]))
    assert asyncio.run(pr.handshake_rtt("tcp://[::1]:443")) == 125
    connect.assert_awaited_once_with("::1", 443, ssl=False)
    writer.write.assert_not_called()
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


def test_wss_upgrade_checks_rfc6455_accept(transport, monkeypatch):
    connect, reader, writer = transport
    # RFC 6455 section 1.3 example for a deterministic handshake.
    monkeypatch.setattr(pr.os, "urandom", lambda size: b"the sample nonce")
    reader.readuntil.return_value = (
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: WebSocket\r\n"
        b"Connection: keep-alive, Upgrade\r\n"
        b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n"
    )
    assert asyncio.run(pr.handshake_rtt("wss://relay.test/health")) >= 0
    connect.assert_awaited_once_with("relay.test", 443, ssl=True)
    assert writer.write.call_args.args[0].startswith(b"GET /health HTTP/1.1\r\nHost: relay.test\r\n")
    writer.close.assert_called_once()


@pytest.mark.parametrize("reply", [
    b"HTTP/1.1 403 Forbidden\r\n\r\n",
    b"HTTP/1.1 101 OK\r\nConnection: upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Accept: x\r\n\r\n",
])
def test_ws_rejections_are_failed_attempts(transport, reply):
    connect, reader, writer = transport
    reader.readuntil.return_value = reply
    assert asyncio.run(pr.probe_endpoint("ws://relay.test", samples=1)) == Health(None)
    connect.assert_awaited_once_with("relay.test", 80, ssl=False)
    writer.close.assert_called_once()


def test_cancelled_upgrade_does_not_wait_for_tls_shutdown(transport):
    _, reader, writer = transport
    reader.readuntil.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(pr.handshake_rtt("wss://relay.test/health"))
    writer.transport.abort.assert_called_once()
    writer.close.assert_called_once()
    writer.wait_closed.assert_not_awaited()


def test_local_broadcast_skips_prober():
    prober = AsyncMock()
    router = VoiceRouter(prober=prober)
    health = asyncio.run(router.probe([LOCAL]))
    prober.assert_not_awaited()
    assert health[LOCAL]["grade"] == "FAST"
    assert health[LOCAL]["rtt_ms"] == 0


def test_provider_checks_run_concurrently_once_each():
    calls = []

    async def run():
        both_started = asyncio.Event()

        async def prober(endpoint):
            calls.append(endpoint)
            if len(calls) == 2:
                both_started.set()
            await both_started.wait()
            return 120

        router = VoiceRouter(prober=prober)
        return await router.probe([GEMINI, GEMINI, QWEN], samples=1)

    health = asyncio.run(run())
    assert set(calls) == {pr.PROVIDERS[p].endpoint for p in (GEMINI, QWEN)}
    assert len(calls) == 2
    assert all(badge["grade"] == "FAST" for badge in health.values())


def test_initial_breaker_is_closed_but_unverified(clock):
    breaker = CircuitBreaker(clock=clock)
    assert breaker.state == CircuitState.CLOSED
    assert not breaker.available
    assert breaker.badge()["grade"] == "UNKNOWN"


def test_complete_failures_count_per_check_not_per_attempt(clock):
    router = VoiceRouter(clock=clock, prober=AsyncMock(return_value=None))
    breaker = router.circuits[GEMINI]
    asyncio.run(router.check(GEMINI, samples=5))
    assert breaker.failures == 1
    assert breaker.state == CircuitState.CLOSED
    assert not breaker.available
    asyncio.run(router.check(GEMINI, samples=3))
    assert breaker.state == CircuitState.OPEN
    assert breaker.failures == 2


def test_success_resets_consecutive_failures(clock):
    breaker = CircuitBreaker(failure_threshold=2, clock=clock)
    for reading in (None, 430, None):
        breaker.record(Health(reading))
    assert breaker.failures == 1
    assert breaker.state == CircuitState.CLOSED


@pytest.mark.parametrize("health", [Health(601), Health(120, 5)])
def test_degradation_trips_immediately(clock, health):
    breaker = CircuitBreaker(failure_threshold=10, clock=clock)
    assert breaker.record(health)
    assert breaker.state == CircuitState.OPEN
    assert breaker.retry_after_s == 30


def test_open_suppresses_checks_without_extending_cooldown(clock):
    prober = AsyncMock(return_value=40)
    router = VoiceRouter(clock=clock, prober=prober)
    breaker = router.circuits[GEMINI]
    breaker.record(Health(700))
    clock.now = 29.5
    assert not asyncio.run(router.check(GEMINI))
    prober.assert_not_awaited()
    assert not breaker.record(Health(10))
    assert breaker.retry_after_s == 0.5
    assert breaker.last == Health(700)


def test_successful_trial_allows_routing_again(clock):
    breaker = CircuitBreaker(clock=clock, cooldown=5)
    breaker.record(Health(701))
    clock.now = 5
    assert breaker.state == CircuitState.HALF_OPEN
    assert not breaker.available
    assert breaker.record(Health(600))
    assert breaker.available
    assert breaker.state == CircuitState.CLOSED
    assert breaker.retry_after_s == 0


@pytest.mark.parametrize("trial", [Health(None), Health(660), Health(90, 5)])
def test_bad_trial_starts_full_new_cooldown(clock, trial):
    breaker = CircuitBreaker(failure_threshold=10, cooldown=5, clock=clock)
    breaker.record(Health(650))
    clock.now = 8
    breaker.record(trial)
    clock.now = 12
    assert breaker.state == CircuitState.OPEN
    assert breaker.retry_after_s == 1


def test_only_one_half_open_trial_is_allowed(clock):
    async def run():
        started, finish = asyncio.Event(), asyncio.Event()

        async def prober(endpoint):
            started.set()
            await finish.wait()
            return 180

        router = VoiceRouter(clock=clock, prober=prober)
        router.circuits[GEMINI].record(Health(650))
        clock.now = 30
        trial = asyncio.create_task(router.check(GEMINI, samples=1))
        await started.wait()
        assert not await router.check(GEMINI, samples=1)
        assert router.select().selected is None
        finish.set()
        assert await trial
        assert router.select().selected == GEMINI

    asyncio.run(run())


def test_cancellation_releases_trial_slot(clock):
    prober = AsyncMock(side_effect=[asyncio.CancelledError(), 99])
    router = VoiceRouter(clock=clock, prober=prober)
    breaker = router.circuits[GEMINI]
    breaker.record(Health(710))
    clock.now = 30
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(router.check(GEMINI, samples=1))
    assert breaker.state == CircuitState.HALF_OPEN
    assert asyncio.run(router.check(GEMINI, samples=1))
    assert breaker.available


@pytest.mark.parametrize("threshold,cooldown", [(0, 1), (True, 2), (1, -1), (2, float("nan"))])
def test_invalid_breaker_configuration(threshold, cooldown):
    with pytest.raises(ValueError):
        CircuitBreaker(threshold, cooldown)


def test_healthy_primary_remains_first_even_when_slower(router):
    plan = router.select()
    assert plan.selected == GEMINI
    assert plan.reason == "primary"
    assert plan.fallbacks == (DOUBAO, QWEN, OPENAI)


@pytest.mark.parametrize("primary,other", [(GEMINI, OPENAI), (OPENAI, GEMINI)])
def test_overseas_degradation_prefers_cn_even_over_faster_relay(router, primary, other):
    router.circuits[primary].record(Health(650))
    plan = router.select(primary)
    assert plan.reason == "open"
    assert plan.selected == DOUBAO
    assert plan.fallbacks == (QWEN, other)
    assert router.circuits[other].available


def test_tie_break_by_loss_then_id(router):
    router.circuits[DOUBAO].record(Health(120, 1))
    assert router.select().fallbacks[:2] == (QWEN, DOUBAO)
    router.circuits[DOUBAO].record(Health(120))
    assert router.select().fallbacks[:2] == (DOUBAO, QWEN)


def test_transient_failure_skips_unreachable_primary_without_lockout(router):
    router.circuits[GEMINI].record(Health(None))
    plan = router.select()
    assert (plan.reason, plan.selected) == ("unreachable", DOUBAO)
    router.circuits[GEMINI].record(Health(200))
    assert router.select().selected == GEMINI


def test_unavailable_fallbacks_are_pruned_until_verified(router, clock):
    router.circuits[QWEN].record(Health(120, 9))
    router.circuits[DOUBAO].record(Health(None))
    assert router.select().fallbacks == (OPENAI,)
    clock.now = 30
    assert router.select().fallbacks == (OPENAI,)
    router.circuits[QWEN].record(Health(120))
    assert router.select().fallbacks == (QWEN, OPENAI)


@pytest.mark.parametrize("language", ["Cantonese", "yue", "YUE_hk", "zh-HK"])
def test_cantonese_duplex_cannot_fall_back_to_broadcast(router, language):
    plan = router.select(language=language)
    assert plan.selected == QWEN
    assert plan.reason == "incompatible"
    assert plan.fallbacks == ()
    router.circuits[QWEN].record(Health(950))
    assert router.select(language=language).selected is None


def test_mandarin_natural_chinese_requirement(router):
    plan = router.select(language="Mandarin", require=["natural_chinese"])
    assert plan.selected == DOUBAO
    assert not plan.fallbacks


def test_broadcast_allows_local_after_cn_and_before_relay(router):
    plan = router.select(mode="broadcast", failover=True)
    assert (plan.selected, *plan.fallbacks) == (DOUBAO, QWEN, LOCAL, OPENAI)
    assert plan.reason == "manual"
    assert router.select().selected == GEMINI


def test_local_can_only_be_selected_for_broadcast(router):
    assert router.select(LOCAL).selected == DOUBAO
    assert router.select(LOCAL, mode="broadcast").selected == LOCAL
    assert router.select(mode="duplex", require=["offline"]).selected is None
    assert router.select(mode="broadcast", require=["offline"]).selected == LOCAL


def test_no_implicit_language_or_capability_downgrade(router):
    assert router.select(language="fr").selected is None
    assert router.select(language="yue", require=["natural_chinese"]).selected is None
    assert router.select(require=["unknown"]).selected is None


def test_unprobed_network_routes_are_excluded():
    router = VoiceRouter()
    assert router.select() == pr.RoutePlan(GEMINI, None, (), "unprobed")
    assert router.select(mode="broadcast").selected == LOCAL


def test_end_to_end_loss_burst_and_automatic_recovery(clock):
    readings = {
        pr.PROVIDERS[GEMINI].endpoint: iter([120, 180, 125, 120, None, 130, 160, 130, 145]),
        pr.PROVIDERS[QWEN].endpoint: iter([180] * 12),
    }

    async def scripted(endpoint):
        return next(readings[endpoint])

    async def run():
        router = VoiceRouter(prober=scripted, clock=clock, cooldown=10)
        for when, expected in [(0, GEMINI), (1, QWEN), (10, QWEN), (11, GEMINI)]:
            clock.now = when
            await router.probe([GEMINI, QWEN])
            assert router.select().selected == expected

    asyncio.run(run())


@pytest.fixture
def cli(monkeypatch, capsys):
    async def offline(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(pr.asyncio, "open_connection", offline)

    def run(*args, stdin="", code=0):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        assert pr.main(args) == code
        captured = capsys.readouterr()
        assert captured.err == ""
        assert len(captured.out.splitlines()) == 1
        data = json.loads(captured.out)
        assert data["schema_version"] == 1
        assert data["command"] == (args[0] if args else None)
        return data

    return run


def test_cli_matrix_schema_and_profiles(cli):
    matrix = cli("matrix")
    assert set(matrix) == {"schema_version", "command", "providers"}
    specs = {row["id"]: row for row in matrix["providers"]}
    assert set(specs) == {GEMINI, OPENAI, QWEN, DOUBAO, LOCAL}
    assert len(matrix["providers"]) == 5
    for name, row in specs.items():
        assert set(row) == {"id", "languages", "capabilities", "route", "zero_cost", "endpoint"}
        assert isinstance(row["languages"], list)
        assert isinstance(row["capabilities"], list)
        assert row["zero_cost"] == (name == LOCAL)
    assert specs[GEMINI]["route"] == specs[OPENAI]["route"] == "overseas_relay"
    assert specs[QWEN]["route"] == specs[DOUBAO]["route"] == "cn_direct"
    assert specs[LOCAL]["endpoint"] is None
    assert "duplex" not in specs[LOCAL]["capabilities"]


def test_cli_probe_badge_schema_and_override(cli, monkeypatch):
    connect = AsyncMock(side_effect=ConnectionRefusedError())
    monkeypatch.setattr(pr.asyncio, "open_connection", connect)
    data = cli("probe", GEMINI, LOCAL, "--endpoint", f"{GEMINI}=tcp://relay.test:9443")
    assert set(data["health"]) == {GEMINI, LOCAL}
    assert data["health"][GEMINI] == {
        "grade": "DEGRADED", "circuit": "CLOSED", "rtt_ms": None, "loss_pct": 100,
        "consecutive_failures": 1, "retry_after_s": 0,
        "badge_color": "red",
        "recommended_action_zh": "连接失败，建议优先尝试国内直连的 Qwen-Omni 或豆包（Doubao）。",
    }
    assert data["health"][LOCAL]["grade"] == "FAST"
    assert data["badge_color"] == "red"
    assert data["recommended_action_zh"] == data["health"][GEMINI]["recommended_action_zh"]
    assert connect.await_count == 3
    connect.assert_awaited_with("relay.test", 9443, ssl=False)


def test_cli_probe_to_select_roundtrip(cli, monkeypatch):
    connect = AsyncMock(side_effect=OSError())
    monkeypatch.setattr(pr.asyncio, "open_connection", connect)
    snapshot = cli("probe", "--samples", "1")
    assert connect.await_count == 4
    output = cli("select", "--snapshot", "-", "--mode", "broadcast", stdin=json.dumps(snapshot))
    assert connect.await_count == 4
    assert set(output) == {
        "schema_version", "command", "plan", "health", "badge_color", "recommended_action_zh",
    }
    assert output["plan"] == {
        "primary": GEMINI, "selected": LOCAL, "fallbacks": [], "reason": "unreachable",
    }


def test_cli_manual_failover_using_snapshot_file(cli, tmp_path):
    path = tmp_path / "probe.json"
    path.write_text(json.dumps({
        "command": "probe", "schema_version": 1,
        "health": {GEMINI: {"rtt_ms": 20}, QWEN: {"rtt_ms": 220}, OPENAI: {"rtt_ms": 75}},
    }), encoding="utf-8")
    output = cli("select", "--snapshot", str(path), "--failover")
    assert output["plan"] == {
        "primary": GEMINI, "selected": QWEN, "fallbacks": [OPENAI], "reason": "manual",
    }
    assert output["health"][DOUBAO]["grade"] == "UNKNOWN"


def test_cli_snapshot_regrades_instead_of_trusting_stale_label(cli):
    snapshot = {"command": "probe", "schema_version": 1,
                "health": {GEMINI: {"grade": "FAST", "rtt_ms": 50, "loss_pct": 7}}}
    data = cli("select", "--snapshot", "-", stdin=json.dumps(snapshot))
    assert data["plan"]["selected"] is None
    assert data["health"][GEMINI]["circuit"] == "OPEN"


def test_cli_live_select_only_probes_compatible_routes(cli, monkeypatch):
    writer = Mock(wait_closed=AsyncMock())
    connect = AsyncMock(return_value=(AsyncMock(), writer))
    monkeypatch.setattr(pr.asyncio, "open_connection", connect)
    data = cli("select", "--language", "Cantonese", "--samples", "1")
    connect.assert_awaited_once_with("dashscope.aliyuncs.com", 443, ssl=False)
    assert data["plan"]["selected"] == QWEN


def test_cli_offline_only_selection(cli):
    output = cli("select", "--mode", "broadcast", "--require", "offline")
    assert output["plan"]["selected"] == LOCAL


def test_cli_simulation_schema_and_cooldown(cli):
    steps = cli("simulate", "--cooldown", "6")["steps"]
    healthy, tripped, suppressed, trial = steps[-4:]
    assert set(healthy) == {"at", "provider", "before", "accepted", "health", "plan"}
    assert healthy["plan"]["selected"] == GEMINI
    assert tripped["health"]["circuit"] == "OPEN"
    assert tripped["plan"]["selected"] == QWEN
    assert not suppressed["accepted"]
    assert suppressed["health"]["retry_after_s"] == 3
    assert trial["before"] == "HALF_OPEN"
    assert trial["health"]["circuit"] == "CLOSED"
    assert trial["plan"]["selected"] == GEMINI


def test_cli_replay_consecutive_failures_and_trial(cli):
    events = [
        {"at": 0, "provider": QWEN, "samples_ms": [100, 900, 105]},
        {"at": 1, "rtt_ms": None}, {"at": 2, "rtt_ms": None},
        {"at": 4, "rtt_ms": 105, "loss_pct": 6}, {"at": 6, "rtt_ms": 122},
    ]
    steps = cli("simulate", "--events", "-", "--cooldown", "2", "--primary", OPENAI,
                stdin=json.dumps(events))["steps"]
    assert steps[0]["health"]["rtt_ms"] == 105
    assert [s["health"]["circuit"] for s in steps] == ["CLOSED", "CLOSED", "OPEN", "OPEN", "CLOSED"]
    assert [s["plan"]["selected"] for s in steps] == [QWEN, QWEN, QWEN, QWEN, OPENAI]


@pytest.mark.parametrize("args", [
    (), ("not-a-command",), ("probe", "unknown"), ("probe", "--samples", "0"),
    ("probe", "--timeout", "nan"), ("probe", "--endpoint", f"{GEMINI}=http://example.test"),
    ("probe", "--endpoint", f"{LOCAL}=tcp://example.test:443"),
    ("select", "--mode", "bad"), ("simulate", "--failure-threshold", "0"),
    ("simulate", "--cooldown", "-2"),
])
def test_cli_usage_errors_are_json(cli, args):
    assert cli(*args, code=2)["error"]


@pytest.mark.parametrize("text", [
    "invalid json", "[]", "{}", '[{"at":0,"provider":[],"rtt_ms":120}]',
    '[{"at":1,"rtt_ms":100},{"at":0,"rtt_ms":200}]', '[{"at":0,"rtt_ms":NaN}]',
    '[{"at":0,"samples_ms":[]}]', '[{"at":0,"samples_ms":[100],"loss_pct":5}]',
])
def test_cli_invalid_simulations_return_json(cli, text):
    assert cli("simulate", "--events", "-", stdin=text, code=2)["error"]


def test_cli_rejects_wrong_snapshot_schema(cli):
    error = cli("select", "--snapshot", "-", stdin='{"schema_version":2}', code=2)
    assert error["error"]
    assert error["badge_color"] == "red"
    assert "输入数据" in error["recommended_action_zh"]


def test_cli_rejects_overflow_without_emitting_invalid_json(cli):
    events = '[{"at":1e308,"rtt_ms":750}]'
    out = cli("simulate", "--events", "-", "--cooldown", "1e308", stdin=events, code=2)
    assert set(out) == {"command", "schema_version", "error"}


def test_real_cli_process_outputs_json():
    script = Path(pr.__file__).resolve()
    run = subprocess.run([sys.executable, str(script), "simulate"], capture_output=True,
                         check=True, text=True, timeout=10)
    assert run.stderr == ""
    assert json.loads(run.stdout)["steps"][-1]["plan"]["selected"] == GEMINI


def _snapshot_text(**readings):
    return json.dumps({
        "schema_version": 1, "command": "probe",
        "health": {name: {"rtt_ms": rtt} for name, rtt in readings.items()},
    })


@pytest.mark.parametrize("rtt,expected", [
    (0, "green"), (199.99, "green"), (200, "yellow"), (600, "yellow"),
    (601, "red"), (None, "red"),
])
def test_desktop_badges_and_banner(cli, rtt, expected):
    result = cli("select", "--snapshot", "-", stdin=_snapshot_text(gemini_live=rtt, qwen_omni=90))
    assert result["badge_color"] == result["health"][GEMINI]["badge_color"] == expected
    for entry in [result, *result["health"].values()]:
        assert entry["badge_color"] in {"green", "yellow", "red"}
        assert any("\u4e00" <= c <= "\u9fff" for c in entry["recommended_action_zh"])
    assert result["health"][LOCAL]["badge_color"] == "green"
    assert result["health"][DOUBAO]["badge_color"] == "yellow"
    assert "尚未检测" in result["health"][DOUBAO]["recommended_action_zh"]


def test_probe_latency_banner_suggests_cn_direct(cli, monkeypatch):
    monkeypatch.setattr(pr, "probe_endpoint", AsyncMock(return_value=Health(610)))
    result = cli("probe", LOCAL, OPENAI)
    assert result["badge_color"] == "red"
    assert result["health"][OPENAI]["circuit"] == "OPEN"
    for term in ("600", "国内直连", "Qwen-Omni", "Doubao"):
        assert term in result["recommended_action_zh"]


def test_select_recommends_only_a_matching_healthy_fallback(cli):
    snapshot = _snapshot_text(gemini_live=800, qwen_omni=95, doubao_realtime=85)
    result = cli("select", "--snapshot", "-", stdin=snapshot)
    assert result["plan"]["selected"] == DOUBAO
    assert "Doubao" in result["recommended_action_zh"]
    assert "Qwen-Omni" not in result["recommended_action_zh"]
    assert "600" in result["recommended_action_zh"]
    assert result["health"][DOUBAO]["badge_color"] == "green"


def test_loss_and_half_open_remain_red_until_trial(clock):
    breaker = CircuitBreaker(clock=clock)
    breaker.record(Health(120, 5))
    assert breaker.badge()["badge_color"] == "red"
    assert "丢包" in breaker.badge()["recommended_action_zh"]
    clock.now = 31
    assert breaker.badge()["badge_color"] == "red"
    assert "重新测速" in breaker.badge()["recommended_action_zh"]
    breaker.record(Health(120))
    assert breaker.badge()["badge_color"] == "green"


def test_no_route_has_actionable_red_banner(cli):
    result = cli("select", "--language", "fr")
    assert result["badge_color"] == "red"
    assert "暂无可用线路" in result["recommended_action_zh"]


def test_state_file_survives_short_lived_processes(tmp_path):
    state = tmp_path / "app" / "circuits.json"
    cmd = [sys.executable, str(Path(pr.__file__).resolve()), "select",
           "--snapshot", "-", "--state-file", str(state)]

    def invoke(rtt):
        run = subprocess.run(cmd, input=_snapshot_text(gemini_live=rtt, qwen_omni=105),
                             text=True, capture_output=True, timeout=10, check=True)
        assert run.stderr == ""
        return json.loads(run.stdout)

    first = invoke(None)
    assert first["health"][GEMINI]["consecutive_failures"] == 1
    assert first["health"][GEMINI]["circuit"] == "CLOSED"
    second = invoke(None)
    assert second["health"][GEMINI]["circuit"] == "OPEN"
    assert second["health"][GEMINI]["consecutive_failures"] == 2
    third = invoke(60)
    assert third["health"][GEMINI]["circuit"] == "OPEN"
    assert third["plan"]["selected"] == QWEN
    assert third["badge_color"] == "red"
    assert 0 < third["health"][GEMINI]["retry_after_s"] <= 30


def test_persistent_probe_is_not_counted_twice_by_select(cli, tmp_path, monkeypatch):
    state = str(tmp_path / "state.json")
    probe = AsyncMock(return_value=Health(None))
    monkeypatch.setattr(pr, "probe_endpoint", probe)
    snapshot = cli("probe", GEMINI, "--state-file", state)
    result = cli("select", "--snapshot", "-", "--state-file", state, stdin=json.dumps(snapshot))
    assert result["health"][GEMINI]["consecutive_failures"] == 1
    assert result["health"][GEMINI]["circuit"] == "CLOSED"
    assert cli("probe", GEMINI, "--state-file", state)["health"][GEMINI]["circuit"] == "OPEN"
    assert probe.await_count == 2


def test_persistent_cooldown_and_healthy_trial(cli, tmp_path, monkeypatch, clock):
    state = tmp_path / "state.json"
    args = ("probe", GEMINI, "--state-file", str(state))
    clock.now = 1_800_000_000
    monkeypatch.setattr(pr.time, "time", clock)
    probe = AsyncMock(side_effect=[Health(750), Health(120)])
    monkeypatch.setattr(pr, "probe_endpoint", probe)
    cli(*args)
    record = json.loads(state.read_text())["circuits"][GEMINI]
    assert record["retry_at_unix"] == pytest.approx(clock.now + 30, abs=0.5, rel=0)
    clock.now += 14
    blocked = cli(*args)["health"][GEMINI]
    assert blocked["retry_after_s"] == pytest.approx(16, abs=0.5)
    assert blocked["circuit"] == "OPEN"
    assert probe.await_count == 1
    clock.now += 17
    healthy = cli(*args)["health"][GEMINI]
    assert healthy["badge_color"] == "green"
    assert healthy["circuit"] == "CLOSED"
    assert probe.await_count == 2
    assert json.loads(state.read_text())["circuits"] == {}


def test_failed_trial_reopens_after_restore(cli, tmp_path, monkeypatch, clock):
    state = str(tmp_path / "state.json")
    args = ("select", "--state-file", state, "--snapshot", "-")
    monkeypatch.setattr(pr.time, "time", clock)
    cli(*args, stdin=_snapshot_text(gemini_live=701))
    clock.now = 35
    failed = cli(*args, stdin=_snapshot_text(gemini_live=None))["health"][GEMINI]
    assert failed["circuit"] == "OPEN"
    assert failed["consecutive_failures"] == 1
    assert failed["retry_after_s"] == pytest.approx(30, abs=0.5)


def test_update_for_other_provider_keeps_lockout_without_reusing_healthy_rtt(cli, tmp_path):
    state = str(tmp_path / "state.json")
    args = ("select", "--state-file", state, "--snapshot", "-")
    cli(*args, stdin=_snapshot_text(gemini_live=750, doubao_realtime=40))
    cli("probe", LOCAL, "--state-file", state)
    result = cli(*args, stdin=_snapshot_text(qwen_omni=150))
    assert result["health"][GEMINI]["circuit"] == "OPEN"
    assert result["health"][DOUBAO]["grade"] == "UNKNOWN"
    assert result["plan"]["selected"] == QWEN


def test_state_save_replaces_complete_sibling_temp_file(cli, tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    original = b'{"schema_version": 1, "circuits": {}}'
    target.write_bytes(original)
    replaced = []
    real_replace = pr.os.replace

    def inspect_replace(src, dst):
        assert Path(dst) == target
        assert Path(src).parent == target.parent
        assert Path(src) != target
        assert target.read_bytes() == original
        replaced.append(json.loads(Path(src).read_text()))
        real_replace(src, dst)

    monkeypatch.setattr(pr.os, "replace", inspect_replace)
    cli("select", "--state-file", str(target), "--snapshot", "-", stdin=_snapshot_text(gemini_live=620))
    assert replaced == [json.loads(target.read_text())]
    assert replaced[0]["circuits"][GEMINI]["last"]["rtt_ms"] == 620
    assert list(tmp_path.iterdir()) == [target]


def test_replace_error_keeps_previous_state_and_cleans_temp(cli, tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    cli("select", "--state-file", str(target), "--snapshot", "-", stdin=_snapshot_text(gemini_live=900))
    previous = target.read_bytes()
    monkeypatch.setattr(pr.os, "replace", Mock(side_effect=OSError("write interrupted")))
    error = cli("probe", LOCAL, "--state-file", str(target), code=2)
    assert "write interrupted" in error["error"]
    assert error["badge_color"] == "red"
    assert "读写权限" in error["recommended_action_zh"]
    assert target.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("corrupt", [
    b"", b"{", b"\xff\xfe", b"[]", b'{"schema_version":1,"circuits":[]}',
    b'{"schema_version":1,"circuits":{"gemini_live":{"last":{"rtt_ms":-100}}}}',
])
def test_corrupt_state_recovers_and_is_replaced(cli, tmp_path, corrupt):
    path = tmp_path / "state.json"
    path.write_bytes(corrupt)
    result = cli("select", "--state-file", str(path), "--snapshot", "-",
                 stdin=_snapshot_text(gemini_live=80))
    assert result["plan"]["selected"] == GEMINI
    assert json.loads(path.read_text()) == {"schema_version": 1, "circuits": {}}


def test_corrupt_record_does_not_drop_valid_lockouts(cli, tmp_path):
    path = tmp_path / "state.json"
    args = ("select", "--state-file", str(path), "--snapshot", "-")
    cli(*args, stdin=_snapshot_text(gemini_live=712, qwen_omni=820))
    data = json.loads(path.read_text())
    data["circuits"][QWEN]["consecutive_failures"] = "bad"
    path.write_text(json.dumps(data))
    result = cli(*args, stdin=_snapshot_text(gemini_live=65, qwen_omni=80))
    assert result["health"][GEMINI]["circuit"] == "OPEN"
    assert result["plan"]["selected"] == QWEN
