"""Offline dialogue, slot, replay and CLI contracts."""

import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

import callpilot_dialogue_fsm as fsm


SCRIPT = Path(fsm.__file__).resolve()
BOOKING = {
    "caller_name": "李华", "date_str": "2028-02-29", "time_slot": "19:30", "party_size": 2,
}


def event(kind, at, **payload):
    return {"type": kind, "timestamp_ms": at, **payload}


def jsonl(events):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in events)


def greeting():
    return [event("ring", 0), event("answer", 100)]


def listening():
    return greeting() + [event("playback_end", 200)]


def speaking():
    return listening() + [event("speech", 300), event("silence", 500), event("response", 900)]


def overlap(at, duration, rms):
    return event("overlap", at, duration_ms=duration, rms=rms)


def assert_rejected(call, row, match=None):
    before = call.report()
    deadline = call.next_deadline_ms
    with pytest.raises(ValueError, match=match):
        call.process(row)
    assert call.report() == before
    assert call.next_deadline_ms == deadline


def test_full_state_graph_and_transition_order():
    call = fsm.DialogueFSM()
    assert call.state == "idle" and call.next_deadline_ms is None
    events = speaking() + [
        overlap(1060, 160, 0.1), event("hold", 1080), event("resume", 50000),
        event("wrapup", 50100), event("hangup", 50200),
    ]
    transitions = [edge for row in events for edge in call.process(row)]
    states = ["idle", "ringing", "greeting", "listening", "thinking", "speaking",
              "interrupted", "listening", "hold", "listening", "wrapup", "ended"]
    assert [edge["from"] for edge in transitions] == states[:-1]
    assert [edge["to"] for edge in transitions] == states[1:]
    assert [edge["timestamp_ms"] for edge in transitions] == [
        0, 100, 200, 850, 900, 1060, 1060, 1080, 50000, 50100, 50200,
    ]
    assert transitions == call.report()["transitions"]
    transitions[0]["to"] = "tampered"
    assert call.report()["transitions"][0]["to"] == "ringing"
    assert call.state == "ended" and not call.summary()["completed"]


@pytest.mark.parametrize(("prefix", "bad"), [
    ([], "answer"),
    ([event("ring", 0)], "ring"),
    (greeting(), "response"),
    (greeting(), "speech"),
    (listening(), "playback_end"),
    (listening(), "response"),
    (listening() + [event("speech", 300), event("silence", 500), event("tick", 850)], "speech"),
    (speaking(), "answer"),
    (speaking(), "confirm"),
    (speaking() + [event("hold", 910)], "hold"),
    (listening() + [event("wrapup", 500)], "resume"),
    (listening() + [event("hangup", 500)], "tick"),
    (listening() + [event("hangup", 500)], "ring"),
])
def test_illegal_transition_is_atomic(prefix, bad):
    call = fsm.DialogueFSM()
    for row in prefix:
        call.process(row)
    assert_rejected(call, event(bad, 1000), "illegal event")


@pytest.mark.parametrize("bad", [
    None, [], {}, {"type": "speech"}, {"timestamp_ms": 210}, event([], 210),
    event("barge_in", 210), event("max_turn", 210), event("silence_endpoint", 210),
    event("speech", 210, extra=True), event("transcript", 210), event("transcript", 210, text=" "),
    event("slots", 210, values=None), event("speech", 199), event("tick", -1),
    event("tick", 200.0), event("tick", True), event("tick", "300"), event("tick", float("nan")),
])
def test_event_validation(bad):
    assert_rejected(fsm.replay(listening()), bad)


@pytest.mark.parametrize("options", [
    {"no_speech_ms": -1}, {"silence_ms": False}, {"max_turn_ms": 1.5},
    {"barge_in_ms": 0}, {"barge_in_rms": 0}, {"barge_in_rms": True},
    {"barge_in_rms": 1.1}, {"barge_in_rms": float("nan")},
])
def test_invalid_config(options):
    with pytest.raises(ValueError):
        fsm.Config(**options)


def test_no_speech_ignores_silence_and_fires_at_exact_deadline_on_late_hangup():
    call = fsm.replay(listening(), config=fsm.Config(no_speech_ms=700))
    call.process(event("silence", 300))
    assert call.process(event("tick", 899)) == []
    assert call.next_deadline_ms == 900
    assert_rejected(call, event("speech", 900), "in wrapup")
    assert call.process(event("hangup", 2000)) == [
        {"from": "listening", "to": "wrapup", "timestamp_ms": 900, "reason": "no_speech_timeout"},
        {"from": "wrapup", "to": "ended", "timestamp_ms": 2000, "reason": "hangup"},
    ]
    assert call.now_ms == 2000
    assert call.summary()["turn_count"] == 0
    assert call.summary()["first_response_ms"] == {"p50": None, "p95": None}


def test_debounce_resets_on_speech_and_repeated_silence_does_not_postpone():
    call = fsm.replay(listening(), config=fsm.Config(silence_ms=100))
    call.process(event("speech", 300))
    call.process(event("silence", 400))
    assert call.next_deadline_ms == 500
    call.process(event("speech", 499))
    assert call.next_deadline_ms == 30300
    call.process(event("silence", 600))
    call.process(event("silence", 680))
    assert call.process(event("tick", 699)) == []
    assert_rejected(call, event("confirm", 700), "pending")
    assert call.process(event("tick", 700)) == [
        {"from": "listening", "to": "thinking", "timestamp_ms": 700, "reason": "silence_endpoint"}
    ]
    assert call.process(event("tick", 710)) == []
    call.process(event("response", 720))
    assert call.report()["turns"] == [
        {"start_ms": 300, "speech_end_ms": 600, "endpoint_ms": 700, "first_response_ms": 120}
    ]


@pytest.mark.parametrize("silence_at", [None, 400, 480])
def test_max_turn_cannot_be_extended_by_continued_speech_or_debounce(silence_at):
    config = fsm.Config(no_speech_ms=50, max_turn_ms=300, silence_ms=100)
    call = fsm.replay(listening(), config=config)
    call.process(event("speech", 200))
    call.process(event("speech", 390))
    if silence_at is not None:
        call.process(event("silence", silence_at))
    assert call.next_deadline_ms == 500
    edges = call.process(event("response", 500))
    assert [e["reason"] for e in edges] == ["max_turn", "response"]
    assert call.response_times_ms == [500 - (silence_at or 500)]
    assert call.next_deadline_ms is None


def test_hold_cancels_inflight_turn_and_resume_rearms_listening():
    call = fsm.replay(listening() + [
        event("speech", 200), event("slots", 300, values=BOOKING), event("silence", 400),
        event("hold", 450), event("tick", 99999),
    ])
    assert call.state == "hold" and call.next_deadline_ms is None
    assert_rejected(call, event("confirm", 100000), "in hold")
    call.process(event("resume", 100000))
    assert call.next_deadline_ms == 105000
    assert call.slots["pending"] == BOOKING
    call.process(event("tick", 105000))
    assert call.state == "wrapup" and not call.report()["turns"]


def test_barge_in_requires_contiguous_loud_speech_and_grants_the_caller_one_turn():
    call = fsm.replay(greeting(), config=fsm.Config(barge_in_ms=120, barge_in_rms=0.2))
    for row in [
        overlap(105, 5, 1),          # click
        overlap(405, 300, 0.199),    # sustained background
        overlap(515, 110, 0.8),      # cough
        overlap(540, 20, 0.6),       # missing 5 ms
        overlap(560, 20, 0),         # resets loud run
        overlap(679, 119, 0.2),
    ]:
        assert call.process(row) == []
        assert call.state == "greeting"
        assert call.summary()["barge_ins"] == 0
    interruption = call.process(overlap(680, 1, 0.2))
    assert [e["to"] for e in interruption] == ["interrupted", "listening"]
    assert call.next_deadline_ms == 30680
    assert_rejected(call, overlap(700, 20, 1), "in listening")
    call.process(event("silence", 750))
    call.process(event("response", 1100))
    assert call.summary()["barge_ins"] == 1
    assert call.response_times_ms == [350]


def test_overlap_only_counts_audio_during_this_playback():
    call = fsm.replay(speaking())
    assert call.process(overlap(950, 300, 0.8)) == []  # only 50 ms since response
    assert_rejected(call, overlap(990, 60, 0.8), "non-overlapping")
    assert call.process(overlap(1059, 109, 0.8)) == []
    call.process(overlap(1060, 1, 0.8))
    assert call.state == "listening"
    call.process(event("silence", 1100))
    call.process(event("response", 1500))
    assert call.process(overlap(1550, 50, 1)) == []
    call.process(overlap(1660, 110, 1))
    assert call.summary()["barge_ins"] == 2


@pytest.mark.parametrize(("duration", "rms"), [
    (0, 0.1), (250, 0.5), (-1, 0), (1.5, 1), (True, 1), (100, -0.1), (100, 1.01),
    (100, float("nan")), (100, float("inf")), (100, True), (100, None),
])
def test_reject_invalid_audio_evidence(duration, rms):
    assert_rejected(fsm.replay(greeting()), overlap(200, duration, rms))


def test_slot_priorities_choices_and_schema_isolation():
    schema = {"slots": {
        "count": {"type": "integer", "min": 1, "max": 4, "priority": 3},
        "city": {"type": "string", "priority": 1, "prompt": "哪个城市？", "choices": ["上海", "東京"]},
        "name": {"type": "string", "priority": 1},
        "note": {"type": "string", "required": False, "priority": 0},
    }}
    slots = fsm.SlotFiller(schema)
    schema["slots"]["city"]["choices"].append("北京")
    assert slots.missing() == ["city", "name", "count"]
    assert slots.next_prompt() == "哪个城市？"
    with pytest.raises(ValueError, match="choice"):
        slots.update({"city": "北京"})
    slots.update({"city": "東京"})
    assert slots.next_prompt() == "Please provide name."
    with pytest.raises(ValueError, match="range"):
        slots.update({"name": "山田", "count": 5})
    assert slots.missing() == ["name", "count"]
    slots.update({"name": "山田", "count": 4})
    assert slots.next_prompt() == "Please confirm these details."
    slots.confirm()
    assert slots.next_prompt() is None


def test_partial_proposals_rejection_and_reconfirmation():
    slots = fsm.SlotFiller()
    initial = slots.snapshot()
    slots.update({"caller_name": "李华"})
    with pytest.raises(ValueError, match="required"):
        slots.confirm()
    assert slots.missing() == ["date_str", "time_slot", "party_size"]
    slots.reject()
    assert slots.snapshot() == initial
    with pytest.raises(ValueError, match="pending"):
        slots.reject()
    slots.update(BOOKING)
    assert not slots.snapshot()["complete"]
    slots.confirm()
    confirmed = slots.snapshot()
    assert confirmed["confirmed"] == BOOKING and confirmed["complete"]
    with pytest.raises(ValueError, match="pending"):
        slots.confirm()
    slots.update({"party_size": 6})
    slots.update({"party_size": 3, "notes": "靠窗"})
    proposed = slots.snapshot()
    assert proposed["values"] == {**BOOKING, "party_size": 3, "notes": "靠窗"}
    assert proposed["confirmed"] == BOOKING and not proposed["complete"]
    slots.reject()
    assert slots.snapshot() == confirmed
    slots.update({"party_size": 5})
    slots.confirm()
    assert slots.snapshot()["confirmed"] == {**BOOKING, "party_size": 5}
    assert confirmed["confirmed"] == BOOKING


@pytest.mark.parametrize("bad", [
    {"party_size": 0}, {"party_size": True}, {"party_size": "3"}, {"party_size": 1.0},
    {"date_str": "2027-02-29"}, {"date_str": "20280101"}, {"date_str": "2028-W01-1"},
    {"date_str": "2028-2-1"}, {"time_slot": "24:00"}, {"time_slot": "03:60"},
    {"time_slot": "9:00"}, {"time_slot": "19:30:00"}, {"caller_name": "　"},
    {"notes": None}, {"nickname": "Tom"},
])
def test_invalid_patch_is_all_or_nothing(bad):
    call = fsm.replay(listening() + [event("slots", 200, values=BOOKING)])
    assert_rejected(call, event("slots", 250, values={"notes": "新增", **bad}))
    assert call.slots["pending"] == BOOKING


@pytest.mark.parametrize("schema", [
    None, [], {}, {"slots": {}}, {"slots": []}, {"slots": {"  ": {"type": "date"}}},
    {"slots": {"x": {"type": "string"}}, "extra": True},
    *[{"slots": {"x": spec}} for spec in (
        0, {}, {"type": "typo"}, {"type": "integer", "min": True},
        {"type": "integer", "min": 3, "max": 2}, {"type": "date", "max": 5},
        {"type": "string", "required": "yes"}, {"type": "time", "priority": -1},
        {"type": "integer", "priority": True}, {"type": "time", "prompt": ""},
        {"type": "string", "require": False}, {"type": "string", "choices": []},
        {"type": "string", "choices": "abc"}, {"type": "date", "choices": ["2027-09-31"]},
        {"type": "integer", "choices": [1, 1]}, {"type": "integer", "min": 1, "choices": [0]},
    )],
])
def test_schema_validation(schema):
    with pytest.raises(ValueError):
        fsm.validate_schema(schema)


def test_replay_preserves_cjk_and_isolates_snapshots():
    text = "您好，予約をお願いします！ 창가 자리로 부탁해요。"
    rows = listening() + [
        event("speech", 250), event("transcript", 300, text=text), event("silence", 310),
        event("slots", 320, values={"caller_name": "李华", "date_str": "2028-02-29"}),
        event("slots", 660, values={"time_slot": "19:30", "party_size": 2}),
        event("response", 720), event("playback_end", 1000), event("speech", 1100),
        event("transcript", 1200, text="确认。"), event("silence", 1200),
        event("confirm", 1550), event("slots", 1560, values={"notes": "靠窗"}), event("reject", 1570),
    ]
    call = fsm.replay(rows)
    assert call.slots["complete"] and not call.summary()["completed"]
    before = call.report()
    assert before["transcripts"] == [
        {"timestamp_ms": 300, "text": text}, {"timestamp_ms": 1200, "text": "确认。"},
    ]
    history = before["slot_history"]
    assert [row["type"] for row in history] == ["slots", "slots", "confirm", "slots", "reject"]
    assert history[0]["missing"] == ["time_slot", "party_size"]
    assert history[1]["pending"] == history[2]["confirmed"] == BOOKING
    assert not history[3]["complete"] and history[4]["complete"]
    before["transcripts"].clear()
    before["slots"]["confirmed"].clear()
    history[0]["values"].clear()
    call.process(event("hangup", 1600))
    assert call.summary()["completed"]
    assert call.report() == fsm.replay(jsonl(rows + [event("hangup", 1600)]).splitlines()).report()
    assert call.summary()["turn_count"] == 2
    assert call.report()["turns"][-1]["first_response_ms"] is None
    assert call.summary()["first_response_ms"] == {"p50": 410, "p95": 410}


def test_nearest_rank_percentiles_include_debounce_and_exclude_greeting():
    events = listening()
    at = 200
    for latency in range(2000, 0, -100):
        events.extend([
            event("speech", at), event("silence", at + 50),
            event("response", at + 50 + latency), event("playback_end", at + 100 + latency),
        ])
        at += 100 + latency
    call = fsm.replay(events, config=fsm.Config(silence_ms=100))
    assert call.state == "listening"  # replay leaves open calls open
    assert call.response_times_ms == list(range(2000, 0, -100))
    assert call.summary()["first_response_ms"] == {"p50": 1000, "p95": 1900}


@pytest.mark.parametrize("seed", range(128))
def test_randomized_multi_turn_streams(seed):
    """Generate expected timings alongside each stream, independently of the FSM."""
    rng = random.Random(seed)
    config = fsm.Config(no_speech_ms=500, max_turn_ms=1000, silence_ms=100, barge_in_ms=120)
    rows = greeting()
    at = 100
    interruptions = 0
    expected = []
    count = rng.randint(3, 12)
    for index in range(count):
        # Each turn starts during the greeting or the previous response.
        at += rng.randint(10, 110)
        rows.append(overlap(at, 10, 1))
        rows.append(overlap(at + 20, 20, 0.001))
        at += 20
        if rng.choice([True, False]):
            split = rng.randint(1, 119)
            rows.append(overlap(at + split, split, 0.25))
            rows.append(overlap(at + 120, 120 - split, 0.25))
            at += 120
            interruptions += 1
        else:
            rows.append(event("playback_end", at))
            if rng.random() < 0.3:
                rows.append(event("hold", at))
                at += rng.randint(500, 10000)
                rows.append(event("resume", at))
            at += rng.randrange(500)
            rows.append(event("speech", at))
        start = at
        if rng.random() < 0.5:
            rows.append(event("silence", start + 50))
            rows.append(event("speech", start + rng.randint(51, 149)))
        rows.append(event("transcript", start + 150, text=rng.choice(["好的", "了解", "OK"])))
        if rng.random() < 0.25:
            speech_end = endpoint = start + 1000
        else:
            speech_end = start + rng.randint(151, 899)
            endpoint = speech_end + 100
            rows.append(event("silence", speech_end))
            rows.append(event("tick", endpoint - 1))
        if rng.choice([True, False]):
            rows.append(event("tick", endpoint))
        if index == 0:
            rows.append(event("slots", endpoint, values=BOOKING))
        elif index == count - 1:
            rows.append(event("confirm", endpoint))
        elif rng.random() < 0.5:
            rows.append(event("slots", endpoint, values={"notes": f"第{index}次"}))
        at = endpoint + rng.randint(0, 900)
        rows.append(event("response", at))
        expected.append({
            "start_ms": start, "speech_end_ms": speech_end, "endpoint_ms": endpoint,
            "first_response_ms": at - speech_end,
        })
    rows.extend([event("wrapup", at + 200), event("hangup", at + 300)])
    report = fsm.replay(rows, config=config).report()
    assert report == fsm.replay(jsonl(rows).splitlines(), config=config).report()
    assert report["state"] == "ended" and report["completed"]
    assert report["barge_ins"] == interruptions
    assert report["turn_count"] == count and report["turns"] == expected
    times = [t["timestamp_ms"] for t in report["transitions"]]
    assert times == sorted(times)
    assert sum(t["to"] == "interrupted" for t in report["transitions"]) == interruptions


def cli(*args, data=""):
    # Isolated Python without site packages checks the standalone runtime contract.
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(SCRIPT), *args],
        input=data, text=True, capture_output=True, timeout=10,
    )


def test_replay_file_and_summary_stdin_use_same_custom_schema(tmp_path):
    schema = tmp_path / "task.json"
    schema.write_text('{"slots":{"request":{"type":"string"}}}', encoding="utf-8")
    result = cli("validate-schema", schema)
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == {"valid": True, "slots": ["request"]}
    rows = listening() + [
        event("speech", 300), event("transcript", 400, text="麻烦回电。"), event("silence", 400),
        event("slots", 500, values={"request": "回电"}), event("confirm", 750),
        event("response", 800), event("hangup", 900),
    ]
    path = tmp_path / "events.jsonl"
    path.write_text(jsonl(rows), encoding="utf-8")
    full = cli("replay", path, "--schema", schema)
    compact = cli("summary", "--schema", schema, data="\n" + jsonl(rows))
    assert full.returncode == compact.returncode == 0
    assert not full.stderr and not compact.stderr
    assert "麻烦回电。" in full.stdout
    expected = fsm.replay(rows, schema=json.loads(schema.read_text(encoding="utf-8")))
    assert json.loads(full.stdout) == expected.report()
    assert json.loads(compact.stdout) == expected.summary()
    assert json.loads(compact.stdout)["completed"]


@pytest.mark.parametrize("command", ["replay", "summary"])
def test_cli_can_reproduce_nondefault_live_thresholds(command):
    rows = greeting() + [
        overlap(180, 80, 0.03), event("silence", 300),
        event("response", 400), event("playback_end", 500), event("tick", 750),
    ]
    result = cli(command, "--barge-in-ms", "80", "--barge-in-rms", "0.03",
                 "--silence-ms", "100", "--no-speech-ms", "250", data=jsonl(rows))
    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["state"] == "wrapup" and report["barge_ins"] == 1
    assert report["first_response_ms"] == {"p50": 100, "p95": 100}


@pytest.mark.parametrize(("args", "data", "diagnostic"), [
    ([], "", "required"),
    (["replay"], "  \n", "empty event stream"),
    (["replay", "-"], "\n{", "line 2"),
    (["summary"], jsonl(greeting()) + "[]", "line 3"),
    (["replay"], jsonl(listening() + [event("tick", 199)]), "line 4"),
    (["replay"], jsonl(listening() + [event("confirm", 200)]), "pending"),
    (["replay"], jsonl([event("answer", 3)]), "illegal event"),
    (["replay"], '{"type":"ring","type":"answer","timestamp_ms":0}', "duplicate JSON key"),
    (["replay", "--schema", "-"], "", "stdin"),
    (["summary", "--max-turn-ms", "-1"], "", "max_turn_ms"),
    (["validate-schema", "-"], "null", "schema"),
    (["validate-schema", "-"], '{"slots":{"x":{"type":"wrong"}}}', "invalid type"),
    (["validate-schema", "-"], '{"slots":{},"slots":{}}', "duplicate JSON key"),
    (["benchmark", "--calls", "0"], "", "calls"),
])
def test_cli_bad_input_exits_two_without_partial_report(args, data, diagnostic):
    result = cli(*args, data=data)
    assert result.returncode == 2 and not result.stdout
    assert diagnostic in result.stderr and "Traceback" not in result.stderr


def test_missing_file_exits_two(tmp_path):
    result = cli("summary", tmp_path / "missing.jsonl")
    assert result.returncode == 2 and "missing.jsonl" in result.stderr
    assert "Traceback" not in result.stderr


def test_default_benchmark_and_reproducible_simulated_metrics():
    result = cli("benchmark")
    assert result.returncode == 0 and not result.stderr
    report = json.loads(result.stdout)
    assert report["calls"] == report["completed_calls"] == 500
    assert report["failures"] == 0 and report["turn_count"] == 1500
    assert report["calls_per_second"] > 0
    assert 0 <= report["processing_ms"]["p50"] <= report["processing_ms"]["p95"]
    assert 400 <= report["first_response_ms"]["p50"] <= report["first_response_ms"]["p95"] <= 850
    assert 0 < report["barge_ins"] < report["turn_count"]
    again = fsm.benchmark(500, seed=42)
    for field in ("barge_ins", "turn_count", "first_response_ms"):
        assert again[field] == report[field]


def test_benchmark_reports_incomplete_calls_and_exits_one(monkeypatch, capsys):
    monkeypatch.setattr(fsm, "_simulate_call", lambda rng: greeting() + [event("hangup", 200)])
    assert fsm.main(["benchmark", "--calls", "2"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["failures"] == 2 and result["completed_calls"] == 0
    assert result["first_response_ms"] == {"p50": None, "p95": None}
