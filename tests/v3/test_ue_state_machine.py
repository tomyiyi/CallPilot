"""Regression and parity tests for the voice dialer UI contract."""

import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

import ue_state_machine as ue
from ue_state_machine import State, UEStateMachine


@pytest.fixture
def ready():
    machine = UEStateMachine()
    machine.dispatch("health", healthy=True)
    machine.dispatch("contact", contact=" Sample ")
    machine.dispatch("fill", slots={"time": " 10:00 ", "party": "2"})
    assert machine.view.state == State.READY
    return machine


@pytest.fixture
def modal(ready):
    ready.dispatch(key="Cmd+Return", latency_ms=601)
    assert ready.view.state == State.FAILOVER_MODAL
    return ready


@pytest.fixture
def live(ready):
    ready.dispatch("dial", latency_ms=600)
    assert ready.view.state == State.ACTIVE_CALL
    return ready


@pytest.fixture
def pending(live):
    live.dispatch(key="Cmd+.")
    assert live.view.state == State.HANGUP_PENDING
    return live


@pytest.fixture
def recap(pending):
    pending.advance(3000)
    assert pending.view.state == State.RECAP
    return pending


def test_initial_banner_and_no_dial_bypass():
    machine = UEStateMachine()
    assert machine.view.public("en")["voiceover"] == "Check call health"
    for action in ("contact", "fill", "dial", "use_primary", "takeover", "undo", "save"):
        assert machine.dispatch(action).error == "unavailable"
    assert machine.view == ue.View()


def test_blocked_health_can_retry_without_charging_preflight_time():
    machine = UEStateMachine("zh")
    failure = machine.dispatch(key="Return", healthy=False)
    assert failure.accepted and failure.after.health == "blocked"
    assert "重试" in failure.announcement("zh")
    assert not machine.dispatch("contact", contact="Sample").accepted
    machine.dispatch(key="Return", after_ms=5000, healthy=True)
    assert machine.view.started_ms == 5000
    assert machine.view.state == State.QUICK_CONTACT
    assert machine.view.focus == "contact"


@pytest.mark.parametrize("payload", [{}, {"healthy": 1}, {"healthy": "yes"}, {"healthy": None},
                                     {"healthy": True, "extra": "unexpected"}])
def test_bad_health_payload_cannot_open_dialer(payload):
    event = UEStateMachine().dispatch("health", **payload)
    assert event.error == "invalid_input"
    assert event.before == event.after


def test_contact_and_slot_validation_preserves_input_screen():
    machine = UEStateMachine()
    machine.dispatch("health", healthy=True)
    assert machine.dispatch("contact", contact="  ").error == "invalid_input"
    assert machine.dispatch(key="Enter", contact="Sample").after.focus == "fill"
    for slots in ({}, [], {"time": None}, {" ": "10"}, {"a": "1", " a ": "2"}):
        assert machine.dispatch("fill", slots=slots).error == "invalid_input"
    assert machine.view.state == State.SLOT_FILL
    assert machine.view.contact == "Sample"


def test_draft_normalization_and_reset(ready):
    assert ready.view.contact == "Sample"
    assert ready.view.slots == (("party", "2"), ("time", "10:00"))
    assert ready.view.recap is None
    assert ready.dispatch(key="Esc", after_ms=87).after == ue.View(now_ms=87)


@pytest.mark.parametrize("ms,ok", [(0, True), (2999, True), (3000, False), (3001, False)])
def test_contact_and_slots_use_total_elapsed_time(ms, ok):
    report = ue.simulate([
        {"action": "health", "healthy": True, "after_ms": 6000},
        {"action": "contact", "contact": "Sample", "after_ms": ms // 2},
        {"action": "fill", "slots": {"time": "10"}, "after_ms": ms - ms // 2},
    ])
    assert report["ok"] is ok
    assert report["measurements"][0]["elapsed_ms"] == ms
    assert report["final"]["state"] == "ready"


def test_unfinished_form_timeout_is_reported():
    result = ue.simulate([{"action": "health", "healthy": True}, {"action": "advance", "ms": 3000}])
    assert not result["ok"]
    assert "timed out" in result["errors"][0]


@pytest.mark.parametrize("latency,state", [(0, State.ACTIVE_CALL), (599, State.ACTIVE_CALL),
                                           (600, State.ACTIVE_CALL), (601, State.FAILOVER_MODAL)])
def test_latency_threshold_is_strict(ready, latency, state):
    event = ready.dispatch(key="Cmd+Enter", latency_ms=latency)
    assert event.after.state == state
    assert event.after.now_ms == latency
    if latency <= 600:
        assert event.after.provider == "primary"
    else:
        assert event.after.provider is None
        assert "延迟" in event.announcement("zh")


@pytest.mark.parametrize("bad", [None, -1, 0.1, "10", True])
def test_invalid_delays_do_not_move_clock(ready, bad):
    assert ready.dispatch("dial", latency_ms=bad).error == "invalid_input"
    with pytest.raises(ValueError):
        ready.advance(bad)
    with pytest.raises(ValueError):
        ready.dispatch("dial", latency_ms=20, after_ms=bad)
    assert ready.view.now_ms == 0


def test_modal_focus_wraps_in_both_directions(modal):
    assert modal.view.focus == "use_backup"
    for key, expected in [("Shift+Tab", "cancel"), ("Tab", "use_backup"),
                          ("Tab", "use_primary"), ("Tab", "cancel"), ("Tab", "use_backup")]:
        assert modal.dispatch(key=key).after.focus == expected
        assert modal.view.state == State.FAILOVER_MODAL


@pytest.mark.parametrize("key", ["Cmd+T", "Cmd+K", "Cmd+.", "Cmd+Z", "Cmd+S", "Cmd+Return"])
def test_modal_blocks_background_shortcuts(modal, key):
    event = modal.dispatch(key=key)
    assert event.error == "modal_trap"
    assert event.before == event.after
    assert "Escape" in event.announcement("en")
    assert "线路" in event.announcement("zh")


def test_modal_also_traps_direct_actions(modal):
    for action in ("hangup", "whisper", "reset", "new_call", "save", "expire"):
        assert modal.dispatch(action).error == "modal_trap"
    assert modal.view.focus == "use_backup"


def test_modal_can_cancel_and_retry_without_losing_slots(modal):
    draft = modal.view.slots
    after = modal.dispatch(key="Escape").after
    assert after.state == State.READY
    assert after.focus == "dial" and after.slots == draft
    assert modal.dispatch("dial", latency_ms=1).after.badge == "ai"


@pytest.mark.parametrize("tabs,provider", [(0, "backup"), (1, "primary"), (2, None)])
def test_modal_return_activates_focused_option(modal, tabs, provider):
    for _ in range(tabs):
        modal.dispatch(key="Tab")
    event = modal.dispatch(key="Return")
    assert event.after.provider == provider
    assert event.after.state == (State.ACTIVE_CALL if provider else State.READY)


@pytest.mark.parametrize("chord", ["Cmd+T", " command + t ", "⌘t", "CMD+T"])
def test_macos_chord_spellings(live, chord):
    event = live.dispatch(key=chord)
    assert event.action == "takeover" and event.after.badge == "human"


@pytest.mark.parametrize("key", ["Cmd+Cmd+T", "Command+cmd+t", "Ctrl+T", "Option+Cmd+.",
                                 "Shift+Cmd+K", "⇧⌘T", "t", ".", "⌃⌘K", "Cmd+Shift+T"])
def test_modifier_conflicts_never_fall_through(live, key):
    event = live.dispatch(key=key)
    assert event.error == "modifier_conflict"
    assert event.before == event.after
    assert "修饰键" in event.announcement("zh")
    assert "modifiers" in event.announcement("en")


@pytest.mark.parametrize("key", ["", "Cmd++T", "Cmd+", "Cmd", "T+Cmd", "Cmd+T+K", "Fn+K",
                                 "Cmd+Q", "Cmd+K", "Cmd+\nT", 123])
def test_invalid_shortcuts_are_announced_without_echo(live, key):
    event = live.dispatch(key=key)
    assert not event.accepted
    assert event.before == event.after
    assert event.announcement("en") == "Unknown shortcut"
    assert event.announcement("zh") == "无效的快捷键"


def test_whisper_focus_send_and_blur(live):
    assert live.dispatch(key="Return", text="not focused").error == "unavailable"
    assert live.dispatch(key="⌘K").after.focus == "whisper"
    assert live.dispatch(key="Return", text=" ").error == "invalid_input"
    sent = live.dispatch(key="Return", text="Ask about time")
    assert sent.effect == "send_whisper"
    assert sent.after.focus == "call"
    assert "Ask about time" not in repr(live.history)
    live.dispatch(key="Cmd+K")
    assert live.dispatch(key="Escape").after.focus == "call"


@pytest.mark.parametrize("delay,ok", [(0, True), (49, True), (50, False), (51, False)])
def test_badge_timing_excludes_idle_time(live, delay, ok):
    live.dispatch(key="Cmd+K")
    event = live.dispatch(key="Cmd+T", after_ms=9000, badge_ms=delay)
    assert event.after.badge == "human" and event.after.focus != "whisper"
    result = ue.verify_history(live.history)
    assert result["ok"] is ok
    assert result["measurements"][-1]["elapsed_ms"] == delay


def test_takeover_cannot_be_retriggered_by_key_repeat(live):
    assert live.dispatch(key="Cmd+T", badge_ms=False).error == "invalid_input"
    live.dispatch(key="Cmd+T")
    assert live.dispatch(key="Cmd+T").error == "unavailable"
    assert live.dispatch(key="Cmd+K").error == "unavailable"
    assert live.dispatch(key="Cmd+R").after.badge == "ai"


@pytest.mark.parametrize("key", [None, "Cmd+K", "Cmd+T"])
def test_undo_restores_exact_mode_focus_and_provider(modal, key):
    modal.dispatch("use_backup")
    if key:
        modal.dispatch(key=key)
    previous = modal.view
    toast = modal.dispatch(key="⌘.")
    assert toast.after.badge == "muted"
    assert toast.after.deadline_ms == previous.now_ms + 3000
    assert "三秒" in toast.announcement("zh")
    assert modal.dispatch(key="Cmd+Z", after_ms=2999).after == replace(
        previous, now_ms=previous.now_ms + 2999
    )
    modal.advance(1)
    assert modal.view.state == previous.state


def test_repeated_hangup_does_not_extend_toast(pending):
    deadline = pending.view.deadline_ms
    event = pending.dispatch(key="Cmd+.", after_ms=2000)
    assert event.error == "unavailable"
    assert event.after.deadline_ms == deadline
    assert event.public("en")["undo_remaining_ms"] == 1000
    assert pending.dispatch(key="Return").after.badge == "ai"
    assert pending.dispatch(key="Cmd+.").after.deadline_ms == deadline + 2000


def test_exact_deadline_precedes_input(pending):
    late = pending.dispatch(key="Cmd+Z", after_ms=3000)
    assert late.error == "unavailable"
    assert late.before.state == State.RECAP
    assert pending.history[-2].action == "expire"
    assert pending.view.deadline_ms is None


def test_crossing_deadline_emits_one_recap_at_exact_instant(pending):
    deadline = pending.view.deadline_ms
    pending.advance(7000)
    expired = [e for e in pending.history if e.action == "expire"]
    assert len(expired) == 1
    assert expired[0].after.now_ms == deadline
    assert "Recap" in expired[0].announcement("en")
    assert pending.view.now_ms == deadline + 4000
    assert ue.verify_history(pending.history)["ok"]


def test_recap_contains_draft_and_is_defensive_copy(recap):
    card = recap.view.recap
    assert card == {"contact": "Sample", "slots": {"time": "10:00", "party": "2"},
                    "provider": "primary"}
    card["slots"].clear()
    assert recap.view.recap["slots"]["time"] == "10:00"


def test_one_click_recap_actions_are_independent_and_idempotent(recap):
    assert recap.dispatch("export").effect == "export_ics"
    assert recap.view.exported and not recap.view.saved
    assert recap.dispatch("save").effect == "save_to_bookings"
    assert recap.dispatch(key="Cmd+E").effect is None
    assert recap.dispatch(key="Cmd+S").effect is None
    assert recap.view.exported and recap.view.saved


def test_keyboard_recap_navigation_and_new_call(recap):
    assert recap.dispatch(key="Return").effect == "save_to_bookings"
    recap.dispatch(key="Tab")
    assert recap.dispatch(key="Return").effect == "export_ics"
    recap.dispatch(key="Tab")
    assert recap.dispatch(key="Return").after == ue.View(now_ms=3600)
    assert ue.verify_history(recap.history)["ok"]


def test_history_is_immutable_and_snapshots_do_not_follow_machine(live):
    first = live.history
    with pytest.raises(FrozenInstanceError):
        first[-1].after.focus = "whisper"
    live.dispatch(key="Cmd+K")
    assert isinstance(first, tuple)
    assert first[-1].after.focus == "call"


def test_history_rejects_missing_event(live):
    assert not ue.verify_history(live.history[1:])["ok"]


def test_history_rejects_mutating_rejection(live):
    rejected = live.dispatch(key="Cmd+S")
    forged = replace(rejected, after=replace(rejected.after, saved=True))
    result = ue.verify_history([*live.history[:-1], forged])
    assert "rejected input" in result["errors"][0]


@pytest.mark.parametrize("change,detail", [
    ({"now_ms": -1}, "clock"),
    ({"now_ms": 601}, "failover"),
    ({"focus": "undo"}, "focus"),
    ({"provider": "backup"}, "data change"),
    ({"contact": "Changed"}, "data change"),
])
def test_history_detects_tampered_dial(live, change, detail):
    forged = replace(live.history[-1], after=replace(live.view, **change))
    report = ue.verify_history([*live.history[:-1], forged])
    assert not report["ok"] and detail in report["errors"][0]


def test_history_rejects_wrong_deadline_and_early_recap(pending):
    forged = replace(pending.history[-1], after=replace(pending.view, deadline_ms=3601))
    assert not ue.verify_history([*pending.history[:-1], forged])["ok"]
    expiry = pending.advance(3000)
    forged = replace(expiry, after=replace(expiry.after, now_ms=3599))
    assert not ue.verify_history([*pending.history[:-1], forged])["ok"]


def test_history_rejects_lost_whisper_focus(live):
    live.dispatch(key="Cmd+K")
    live.dispatch(key="Cmd+.")
    undo = live.dispatch("undo")
    forged = replace(undo, after=replace(undo.after, focus="call"))
    result = ue.verify_history([*live.history[:-1], forged])
    assert "undo lost" in result["errors"][0]


def test_graph_explores_all_states_and_controls():
    graph = ue.audit_graph()
    assert graph["states"] == sorted(s.value for s in State)
    assert graph["views"] > len(State)
    assert graph["ok"] and graph["dead_ends"] == []
    assert graph["unreachable_controls"] == []


def test_graph_detects_unreachable_focus_even_when_all_states_reachable(monkeypatch):
    monkeypatch.delitem(ue.SHORTCUTS[State.ACTIVE_CALL], "Cmd+K")
    graph = ue.audit_graph()
    assert not graph["ok"]
    assert graph["unreachable"] == []
    assert "active_call.whisper" in graph["unreachable_controls"]


def test_graph_detects_closed_loop_with_no_completion(monkeypatch):
    for state in (State.ACTIVE_CALL, State.HUMAN_TAKEOVER):
        monkeypatch.delitem(ue.SHORTCUTS[state], "Cmd+.")
    result = ue.audit_graph()
    assert not result["ok"]
    assert "recap" in result["unreachable"]
    assert any(r["state"] == "active_call" and not r["can_finish"] for r in result["dead_ends"])


def test_graph_detects_missing_restart_path_and_simulator_fails(monkeypatch):
    monkeypatch.setitem(ue.SHORTCUTS, State.RECAP, {"Cmd+S": "save", "Cmd+E": "export"})
    report = ue.simulate(ue.example_flows()["primary"])
    assert not report["ok"]
    assert any(r["state"] == "recap" and not r["can_restart"] for r in report["graph"]["dead_ends"])


def test_shortcut_table_unique_localized_and_focus_aware():
    en, zh = ue.shortcuts("en"), ue.shortcuts("zh")
    assert len(en) == len(zh)
    assert len({(r["state"], r["focus"], r["key"]) for r in en}) == len(en)
    for row, translated in zip(en, zh):
        assert row["action"] == translated["action"]
        assert row["voiceover"] != translated["voiceover"]
        assert ue.normalize_shortcut(row["key"]) == row["key"]
        if row["state"] in ("recap", "failover_modal") and row["key"] == "Return":
            assert row["action"] == row["focus"]


def test_simulation_deterministic_and_redacted():
    script = ue.example_flows()["primary"]
    encoded = json.dumps(script)
    first = ue.simulate(script)
    assert first == ue.simulate(script)
    assert encoded == json.dumps(script)
    assert first["ok"]
    public = json.dumps(first)
    for value in ("Sample", "10:00", "Confirm time"):
        assert value not in public


def test_simulator_requires_explicit_rejection_expectations():
    script = [{"key": "Cmd+T"}]
    assert not ue.simulate(script)["ok"]
    script[0]["expect"] = {"accepted": False}
    assert ue.simulate(script)["ok"]
    script[0]["expect"] = {"error": "unavailable", "announcement": "当前无法执行此操作"}
    assert ue.simulate(script, "zh")["ok"]
    assert not ue.simulate(script, "en")["ok"]


def test_simulator_reports_all_expectation_failures_with_step_numbers():
    result = ue.simulate([
        {"action": "health", "healthy": True, "expect": {"state": "ready", "accepted": 1}},
        {"action": "contact", "contact": "Sample", "expect": {"focus": "undo"}},
    ])
    assert not result["ok"] and len(result["errors"]) == 3
    assert "step 0 state" in result["errors"][0]
    assert "step 1 focus" in result["errors"][-1]


@pytest.mark.parametrize("script", [
    [], None, {}, [1], [{}], [{"action": "dial", "key": "Cmd+Return"}],
    [{"action": "advance", "ms": 1, "after_ms": 1}], [{"action": "advance", "ms": True}],
    [{"key": "Return", "expect": []}], [{"key": "Return", "expect": {"typo": "x"}}],
])
def test_malformed_scripts_are_input_errors(script):
    with pytest.raises(ValueError):
        ue.simulate(script)


def test_audit_detects_incomplete_journey_but_supports_prefix_simulation():
    script = [{"key": "Return", "healthy": True}]
    assert ue.simulate(script)["ok"]
    result = ue.audit_flows({"partial": script})
    assert not result["ok"]
    assert "recap" in result["flows"]["partial"]["errors"][0]


def test_built_in_journeys_pass_in_both_languages():
    en, zh = ue.audit_flows(), ue.audit_flows(locale="zh")
    assert en["ok"] and zh["ok"]
    assert en["graph"] == zh["graph"]
    assert en["flows"]["failover"]["final"]["provider"] == "backup"
    assert en["flows"]["recovery"]["final"]["state"] == "preflight"
    assert en["flows"]["primary"]["final"]["saved"]


def raw_cli(*args, stdin=""):
    result = subprocess.run(
        [sys.executable, "-B", str(Path(ue.__file__).resolve()), *args],
        input=stdin, encoding="utf-8", capture_output=True, timeout=10, check=False,
    )
    assert result.stderr == ""
    return result.returncode, result.stdout


def cli(*args, stdin=""):
    code, output = raw_cli(*args, stdin=stdin)
    return code, json.loads(output)


def test_cli_shortcuts_filter_and_locale():
    code, result = cli("shortcuts", "--state", "human_takeover", "--locale", "zh")
    assert code == 0 and result["ok"]
    assert {r["key"]: r["voiceover"] for r in result["shortcuts"]} == {
        "Cmd+.": "挂断通话", "Cmd+R": "恢复 AI 通话",
    }


def test_cli_named_flow_matches_python_contract():
    code, result = cli("simulate", "--flow", "failover")
    assert code == 0
    assert result == ue.simulate(ue.example_flows()["failover"])


def test_cli_simulate_stdin_budget_failure():
    script = ue.example_flows()["primary"]
    script[2]["after_ms"] = 2500
    code, result = cli("simulate", stdin=json.dumps(script))
    assert code == 1
    assert not result["ok"] and "3000" in result["errors"][0]


def test_cli_audit_custom_suite():
    flows = {"complete": ue.example_flows()["recovery"], "partial": [{"action": "advance", "ms": 0}]}
    code, result = cli("audit-flows", "-", "--locale", "zh", stdin=json.dumps(flows))
    assert code == 1
    assert result == ue.audit_flows(flows, "zh")


def test_cli_built_in_audit():
    code, result = cli("audit-flows")
    assert code == 0
    assert result == ue.audit_flows()


@pytest.mark.parametrize("args,stdin", [
    (("shortcuts", "--locale", "fr"), ""),
    (("simulate", "--flow", "absent"), ""),
    (("simulate", "-"), "{"),
    (("simulate", "-"), '[{"action":"advance","ms":-1}]'),
    (("audit-flows", "-"), "null"),
    (("audit-flows", "-"), "[]"),
    (("simulate", "does-not-exist.json"), ""),
])
def test_cli_reports_json_input_errors(args, stdin):
    code, result = cli(*args, stdin=stdin)
    assert code == 2
    assert not result["ok"] and result["error"]


def test_cli_rejects_reserved_payload_field_without_traceback():
    code, result = cli("simulate", "-", stdin='[{"action":"health","healthy":true,"self":1}]')
    assert code == 1
    assert result["history"][-1]["error"] == "invalid_input"


def test_machine_uses_its_locale_by_default():
    event = UEStateMachine("zh").dispatch(key="Cmd+T")
    assert event.announcement() == "当前无法执行此操作"
    assert event.public()["voiceover"] == "检查通话环境"
    with pytest.raises(ValueError):
        UEStateMachine("fr")


def test_script_step_indices_group_timer_and_key():
    steps = ue.example_flows()["primary"][:7]
    assert steps[-1]["key"] == "Cmd+."
    steps.append({"key": "Cmd+S", "after_ms": 3300, "expect": {"step": 7, "saved": True}})
    report = ue.simulate(steps)
    assert report["ok"]
    assert [e["action"] for e in report["history"] if e["step"] == 7] == [
        "expire", "advance", "save"
    ]


def test_example_inputs_are_independent():
    flows = ue.example_flows()
    flows["primary"][2]["slots"].clear()
    assert flows["failover"][2]["slots"] == {"time": "10:00"}


def test_audit_rejects_unfinished_second_call():
    flows = ue.example_flows()
    journey = flows["recovery"] + flows["primary"][:4]
    assert not ue.audit_flows({"unfinished": journey})["ok"]
    journey.extend(flows["primary"][4:])
    assert ue.audit_flows({"complete": journey})["ok"]


@pytest.mark.parametrize("keys,accepted,restored", [
    (("Cmd+T", "Cmd+K", "Cmd+."), (True, False, True), ("human", "resume_ai")),
    (("Cmd+K", "Cmd+T", "Cmd+."), (True, True, True), ("human", "resume_ai")),
    (("Cmd+T", "Cmd+.", "Cmd+K"), (True, True, False), ("human", "resume_ai")),
    (("Cmd+K", "Cmd+.", "Cmd+T"), (True, True, False), ("ai", "whisper")),
    (("Cmd+.", "Cmd+K", "Cmd+T"), (True, False, False), ("ai", "call")),
    (("Cmd+.", "Cmd+T", "Cmd+K"), (True, False, False), ("ai", "call")),
])
def test_same_tick_call_shortcuts_follow_delivery_order(live, keys, accepted, restored):
    start = live.view.now_ms
    burst = [live.dispatch(key=key) for key in keys]
    assert tuple(event.accepted for event in burst) == accepted
    assert all(event.after.now_ms == start for event in burst)
    assert all(event.error == "unavailable" for event in burst if not event.accepted)
    assert live.view.deadline_ms == start + 3000
    assert sum(event.action == "hangup" for event in burst) == 1
    undo = live.dispatch(key="Cmd+Z", after_ms=2999)
    assert (undo.after.badge, undo.after.focus) == restored
    assert ue.verify_history(live.history)["ok"]


def test_rapid_modifier_changes_and_auto_repeat_do_not_latch_or_extend_undo(live):
    live.dispatch(key="⌘K")
    for key in ("⇧⌘T", "Cmd+Cmd+K", "⌥⌘.", "Ctrl+Cmd+T"):
        event = live.dispatch(key=key, after_ms=1)
        assert event.error == "modifier_conflict" and event.before == event.after
        assert event.after.focus == "whisper"
    takeover = live.dispatch(key="⌘T", badge_ms=49)
    assert takeover.after.badge == "human"
    for key in ("Cmd+T", "Cmd+K"):
        assert live.dispatch(key=key, after_ms=1).error == "unavailable"
    toast = live.dispatch(key="⌘.")
    for key in ("Cmd+.", "Cmd+K", "Cmd+T", "Cmd+.") * 4:
        event = live.dispatch(key=key, after_ms=1)
        assert event.error == "unavailable"
        assert event.before == event.after
        assert event.after.deadline_ms == toast.after.deadline_ms
    live.advance(3000 - 16)
    assert live.view.state == State.RECAP
    assert [e.action for e in live.history if e.action in ("takeover", "hangup", "expire")] == [
        "takeover", "hangup", "expire"
    ]
    check = ue.verify_history(live.history)
    assert check["ok"] and check["measurements"][-1]["elapsed_ms"] == 49


@pytest.mark.parametrize("navigation,focus,provider", [
    (None, "use_backup", "backup"), ("Tab", "use_primary", "primary"),
    ("Shift+Tab", "cancel", None),
])
def test_modal_rejected_burst_never_changes_return_target(modal, navigation, focus, provider):
    if navigation:
        modal.dispatch(key=navigation)
    initial = modal.view
    assert initial.focus == focus
    for key, reason in [
        ("⌘K", "modal_trap"), ("Cmd+Shift+T", "modifier_conflict"),
        ("⌘.", "modal_trap"), ("Ctrl+Tab", "modifier_conflict"),
        ("Cmd+T", "modal_trap"), ("Cmd+Cmd+.", "modifier_conflict"),
        ("Cmd+Return", "modal_trap"), ("Cmd++K", "invalid_shortcut"),
    ]:
        event = modal.dispatch(key=key)
        assert event.error == reason and event.effect is None
        assert event.after == initial
        assert event.announcement("en") != event.announcement("zh")
    assert modal.dispatch("hangup").error == "modal_trap"
    chosen = modal.dispatch(key="Return")
    assert chosen.action == focus and chosen.after.provider == provider
    assert chosen.after.focus == ("call" if provider else "dial")
    assert ue.verify_history(modal.history)["ok"]


@pytest.mark.parametrize("steps", [
    [{"action": "advance", "ms": 2**63}],
    [{"action": "advance", "ms": 2**63 - 1}, {"action": "advance", "ms": 1}],
    [{"action": "health", "healthy": True, "after_ms": 2**63}],
    ue.example_flows()["primary"][:3] + [{"action": "dial", "latency_ms": 2**63 - 1}],
    ue.example_flows()["primary"][:4] + [{"key": "Cmd+T", "badge_ms": 2**63 - 1}],
    ue.example_flows()["primary"][:4] + [{"key": "Cmd+.", "after_ms": 2**63 - 3000}],
])
def test_cli_rejects_swift_timestamp_overflow(steps):
    code, report = cli("simulate", "-", stdin=json.dumps(steps))
    assert code == 2 and report["ok"] is False
    assert "Int64" in report["error"]


# Compile once from memory. Each input line is a test-only schema tag, a tab
# and the unmodified CLI JSON. Re-encoding lets pytest check every decoded value.
_SWIFT_CONTRACT = r"""
import Foundation

enum State: String, Codable {
    case preflight, quick_contact, slot_fill, ready, failover_modal
    case active_call, human_takeover, hangup_pending, recap
}
struct Screen: Codable {
    let state: State
    let health, focus, voiceover: String
    let provider, badge: String?
    let nowMs: Int64
    let undoDeadlineMs, undoRemainingMs: Int64?
    let slotCount: Int
    let saved, exported: Bool
}
struct Event: Codable {
    struct Change: Codable {
        let step: Int
        let fromState: State
        let action, announcement: String
        let accepted: Bool
        let error, effect: String?
    }
    let screen: Screen
    let change: Change
    // The wire format flattens the screen and event metadata into a single row.
    init(from decoder: Decoder) throws {
        screen = try Screen(from: decoder)
        change = try Change(from: decoder)
    }
    func encode(to encoder: Encoder) throws {
        try screen.encode(to: encoder)
        try change.encode(to: encoder)
    }
}
struct Measurement: Codable {
    let index: Int
    let metric: String
    let elapsedMs, exclusiveLimitMs: Int64
    let ok: Bool
}
struct Graph: Codable {
    struct DeadEnd: Codable {
        let state: State
        let focus, health: String
        let provider, resumeFocus: String?
        let saved, exported, canRestart, canFinish: Bool
    }
    let ok: Bool
    let views: Int
    let states, unreachable: [State]
    let unreachableControls: [String]
    let deadEnds: [DeadEnd]
}
struct Simulation: Codable {
    let ok: Bool
    let locale: String
    let errors: [String]
    let final: Screen
    let measurements: [Measurement]
    let history: [Event]
    let graph: Graph
}
struct Shortcuts: Codable {
    struct Binding: Codable {
        let state: State
        let focus, key, action, voiceover: String
    }
    let ok: Bool
    let locale: String
    let shortcuts: [Binding]
}
struct Audit: Codable {
    struct Flow: Codable {
        let ok: Bool
        let errors: [String]
        let final: Screen
        let measurements: [Measurement]
    }
    let ok: Bool
    let locale: String
    let graph: Graph
    let flows: [String: Flow]
}
struct InputError: Codable {
    let ok: Bool
    let error: String
}

let decoder = JSONDecoder()
decoder.keyDecodingStrategy = .convertFromSnakeCase
let encoder = JSONEncoder()
encoder.keyEncodingStrategy = .convertToSnakeCase

func check<T: Codable>(_ schema: T.Type, _ data: Data) throws {
    let report = try decoder.decode(schema, from: data)
    print(String(decoding: try encoder.encode(report), as: UTF8.self))
}

while let line = readLine() {
    let parts = line.split(separator: "\t", maxSplits: 1)
    guard parts.count == 2 else { exit(2) }
    let data = Data(parts[1].utf8)
    do {
        switch parts[0] {
        case "simulate": try check(Simulation.self, data)
        case "shortcuts": try check(Shortcuts.self, data)
        case "audit-flows": try check(Audit.self, data)
        case "error": try check(InputError.self, data)
        default: exit(2)
        }
    } catch {
        FileHandle.standardError.write(Data("\(parts[0]) failed: \(error)\n".utf8))
        exit(1)
    }
}
"""


def _omit_null_fields(value):
    # Synthesized Swift Encodable omits nil fields instead of writing JSON null.
    if isinstance(value, dict):
        return {k: _omit_null_fields(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_omit_null_fields(v) for v in value]
    return value


@pytest.fixture(scope="module")
def swift_reports():
    swift = shutil.which("swift")
    if swift is None:
        pytest.skip("the Foundation integration check requires a Swift toolchain")
    inputs = []
    originals = {}

    def collect(name, command, *args, stdin="", expected=0):
        code, raw = raw_cli(command, *args, stdin=stdin)
        assert code == expected, name
        tag = "error" if code == 2 else command
        inputs.append(f"{tag}\t{raw}")
        originals[name] = json.loads(raw)

    for locale in ("en", "zh"):
        for flow in ("primary", "failover", "recovery"):
            collect((locale, flow), "simulate", "--flow", flow, "--locale", locale)
        for command in ("shortcuts", "audit-flows"):
            collect((locale, command), command, "--locale", locale)
    collect("maximum", "simulate", stdin=json.dumps([{"action": "advance", "ms": 2**63 - 1}]))
    collect("rejected", "simulate", "--locale", "zh", stdin='[{"key":"Cmd+."}]', expected=1)
    collect("partial", "audit-flows", "-", stdin='{"未完成":[{"action":"advance","ms":1}]}', expected=1)
    collect("malformed", "simulate", stdin="{}", expected=2)

    with tempfile.TemporaryDirectory(prefix="ue-swift-") as cache:
        completed = subprocess.run(
            [swift, "-module-cache-path", cache, "-e", _SWIFT_CONTRACT],
            input="".join(inputs), encoding="utf-8", capture_output=True, timeout=90,
        )
    assert completed.returncode == 0, completed.stderr
    rows = completed.stdout.splitlines()
    assert len(rows) == len(originals)
    reports = dict(zip(originals, map(json.loads, rows)))
    for name, original in originals.items():
        assert reports[name] == _omit_null_fields(original), name
    return reports


@pytest.mark.parametrize("locale,labels,modal_message,recap_message", [
    ("en", ("Take over call", "Whisper to AI", "Hang up"),
     "Choose a route or press Escape", "Call ended. Recap ready"),
    ("zh", ("人工接管通话", "向 AI 耳语", "挂断通话"),
     "请选择线路或按退出键取消", "通话已结束，摘要已生成"),
])
def test_foundation_decodes_voiceover_and_history(swift_reports, locale, labels,
                                                 modal_message, recap_message):
    rows = swift_reports[locale, "shortcuts"]["shortcuts"]
    by_key = {row["key"]: row["voiceover"] for row in rows if row["focus"] == "call"}
    assert tuple(by_key[k] for k in ("Cmd+T", "Cmd+K", "Cmd+.")) == labels
    audit = swift_reports[locale, "audit-flows"]
    assert audit["locale"] == locale and audit["graph"]["dead_ends"] == []
    for name, summary in audit["flows"].items():
        simulation = swift_reports[locale, name]
        assert simulation["final"] == summary["final"]
        assert simulation["measurements"] == summary["measurements"]
    history = swift_reports[locale, "failover"]["history"]
    rejection = next(e for e in history if e.get("error") == "modal_trap")
    assert rejection["announcement"] == modal_message
    assert rejection["from_state"] == rejection["state"] == "failover_modal"
    assert next(e for e in history if e["action"] == "whisper")["voiceover"] == labels[1]
    assert next(e for e in history if e["action"] == "expire")["announcement"] == recap_message


def test_foundation_decodes_int64_limits_and_error_reports(swift_reports):
    assert swift_reports["maximum"]["final"]["now_ms"] == 2**63 - 1
    assert swift_reports["rejected"]["history"][0]["error"] == "unavailable"
    assert swift_reports["partial"]["flows"]["未完成"]["errors"]
    assert swift_reports["malformed"]["ok"] is False
