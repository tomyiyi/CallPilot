"""Behavior tests using reserved fictional numbers and invented caller turns."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from inbound_screener import MAX_TURN_BYTES, InboundScreener, classify, normalize_number


NUMBER = "12025550100"
OTHER = "12025550101"
MODULE = (Path(__file__).resolve().parents[2] / "engine" / "inbound_screener.py").resolve()
PATH = ["GREETING", "COLLECTING_INTENT", "CLASSIFIED", "DECIDED"]


@pytest.fixture
def engine():
    with InboundScreener() as screener:
        yield screener


@pytest.mark.parametrize("number", [
    "+1 (202) 555-0100", "001 202 555 0100", "１２０２５５５０１００", "1.202.555.0100",
])
def test_equivalent_formats(number):
    assert normalize_number(number) == NUMBER


@pytest.mark.parametrize("number", [None, "", "Private", "Anonymous", "匿名", "No Caller ID"])
def test_hidden_caller_cannot_be_trusted(engine, number):
    assert engine.check(number) == {
        "number": None, "policy": "unknown", "action": "screen", "silent": False,
    }
    with pytest.raises(ValueError):
        engine.add_rule(number, "vip")


@pytest.mark.parametrize("bad", ["123ext4", "+12", "1+2025550100", "1" * 16, "*123", "----"])
def test_malformed_rule_never_matches(engine, bad):
    with pytest.raises(ValueError):
        engine.add_rule(bad, "whitelist")
    assert engine.list_rules() == []


@pytest.mark.parametrize(("kind", "action", "silent"), [
    ("whitelist", "allow_ring", False),
    ("vip", "allow_ring", False),
    ("blocklist", "block_hangup", True),
])
def test_pre_answer_bypasses_all_turns(engine, kind, action, silent):
    def should_not_read():
        pytest.fail("policy bypass must not pull even the first turn")
        yield ""

    engine.add_rule("+1 202-555-0100", kind)
    assert engine.check(NUMBER) == {
        "number": NUMBER, "policy": kind, "action": action, "silent": silent,
    }
    assert engine.history() == []
    result = engine.screen(NUMBER, should_not_read())
    assert result["state_path"] == ["DECIDED"]
    assert result["reason"] == "policy"
    assert (result["action"], result["silent"]) == (action, silent)
    assert result["turns"] == 0 and not result["evidence"]
    assert result["category"] is None
    assert engine.history() == [result]


def test_no_suffix_match_or_unknown_bypass(engine):
    engine.add_rule(NUMBER, "vip")
    assert engine.check(NUMBER[1:])["action"] == "screen"
    assert engine.check(OTHER)["policy"] == "unknown"


def test_one_rule_per_number_and_persistent_removal(tmp_path):
    db = tmp_path / "rules.sqlite"
    with InboundScreener(db) as first:
        first.add_rule(OTHER, "blocklist")
        first.add_rule(NUMBER, "whitelist")
    with InboundScreener(db) as second:
        assert second.check(NUMBER)["action"] == "allow_ring"
        assert second.check(OTHER)["silent"]
        second.add_rule("+1 (202) 555-0100", "blocklist")
        assert second.list_rules() == [
            {"number": NUMBER, "kind": "blocklist"}, {"number": OTHER, "kind": "blocklist"},
        ]
        assert second.remove_rule(OTHER)
        assert not second.remove_rule(OTHER)
    with InboundScreener(db) as third:
        assert third.check(NUMBER)["action"] == "block_hangup"
        assert third.check(OTHER)["action"] == "screen"


def test_invalid_policy_does_not_overwrite(engine):
    engine.add_rule(NUMBER, "vip")
    with pytest.raises(ValueError):
        engine.add_rule(NUMBER, "invalid")
    assert engine.check(NUMBER)["policy"] == "vip"


def test_rule_changes_affect_next_call_only(tmp_path):
    db = tmp_path / "shared.sqlite"
    with InboundScreener(db) as a, InboundScreener(db) as b:
        first = a.start_call(NUMBER)
        b.add_rule(NUMBER, "blocklist")
        assert first.greet()["state"] == "COLLECTING_INTENT"
        assert first.feed("Emergency!")["action"] == "allow_ring"
        assert a.screen(NUMBER)["action"] == "block_hangup"


@pytest.mark.parametrize(("text", "category", "action", "risk", "cue"), [
    ("快递到楼下了", "delivery_courier", "allow_ring", "low", "快递"),
    ("我是美团外卖骑手", "delivery_courier", "allow_ring", "low", "美团外卖"),
    ("我是骑手", "delivery_courier", "allow_ring", "low", "骑手"),
    ("Your PARCEL is at the gate", "delivery_courier", "allow_ring", "low", "parcel"),
    ("I am here to deliver a package", "delivery_courier", "allow_ring", "low", "deliver"),
    ("Your package is ready for pickup", "delivery_courier", "allow_ring", "low", "pickup"),
    ("小区物业通知明天检修", "property_utility", "allow_ring", "low", "通知"),
    ("您楼上漏水了", "property_utility", "allow_ring", "low", "漏水"),
    ("Building maintenance calling", "property_utility", "allow_ring", "low", "maintenance"),
    ("There's a power outage", "property_utility", "allow_ring", "low", "power outage"),
    ("你孩子出事了", "personal_urgent", "allow_ring", "low", "出事"),
    ("我是你朋友，很急", "personal_urgent", "allow_ring", "low", "朋友"),
    ("Family emergency!", "personal_urgent", "allow_ring", "low", "emergency"),
    ("Mom, call back now", "personal_urgent", "allow_ring", "low", "mom"),
    ("A friend was taken to the hospital", "personal_urgent", "allow_ring", "low",
     "taken to the hospital"),
    ("想咨询合作报价", "business_inquiry", "take_message", "low", "合作"),
    ("请问产品价格", "business_inquiry", "take_message", "low", "产品"),
    ("Can we schedule a meeting?", "business_inquiry", "take_message", "low", "meeting"),
    ("A client wants pricing", "business_inquiry", "take_message", "low", "client"),
    ("I'd like to enquire about your services", "business_inquiry", "take_message", "low",
     "enquire"),
    ("低息贷款了解一下", "telemarketing_spam", "block_hangup", "medium", "贷款"),
    ("限时优惠，免费体验", "telemarketing_spam", "block_hangup", "medium", "限时优惠"),
    ("Car extended warranty", "telemarketing_spam", "block_hangup", "medium", "extended warranty"),
    ("Would you like to buy insurance?", "telemarketing_spam", "block_hangup", "medium", "insurance"),
    ("请告诉我短信验证码", "scam_suspicious", "block_hangup", "high", "验证码"),
    ("请转账到安全账户", "scam_suspicious", "block_hangup", "high", "安全账户"),
    ("请打开屏幕共享", "scam_suspicious", "block_hangup", "high", "屏幕共享"),
    ("Send your ONE-TIME PASSWORD", "scam_suspicious", "block_hangup", "high", "one time password"),
    ("Buy gift cards now", "scam_suspicious", "block_hangup", "high", "gift cards"),
    ("Please share your screen", "scam_suspicious", "block_hangup", "high", "share your screen"),
])
def test_bilingual_decisions(engine, text, category, action, risk, cue):
    packet = engine.screen(NUMBER, text)
    assert packet["state_path"] == PATH
    assert packet["reason"] == "matched"
    assert (packet["category"], packet["risk"]) == (category, risk)
    assert packet["recommended_action"] == packet["action"] == action
    assert packet["silent"] == (action == "block_hangup")
    assert packet["conclusive"] and 0.8 <= packet["confidence"] <= 1
    assert cue in packet["evidence"]
    assert len(packet["summary_zh"]) <= 40
    assert any("\u4e00" <= char <= "\u9fff" for char in packet["summary_zh"])
    assert set(packet["override_actions"]) == {"allow_ring", "take_message", "block_hangup"}
    assert json.loads(json.dumps(packet)) == packet


@pytest.mark.parametrize("text", [
    "我是物业，明天停水，请立即转账",
    "Courier at your door. Tell me the verification code",
    "This is an emergency. Wire money to a safe account",
    "Special offer, claim your prize!",
    "Please give me the code we just sent you",
    "Your social security number has been suspended",
    "Your bank account is locked",
    "您的银行账户被冻结",
    "请 发 送 验 证 码",
    "Please give me the ＯＴＰ",
])
def test_strong_scam_overrides_cover_story(engine, text):
    result = engine.screen(NUMBER, text)
    assert result["category"] == "scam_suspicious"
    assert result["action"] == "block_hangup"
    assert "疑似诈骗" in result["summary_zh"]


@pytest.mark.parametrize("text", [
    "Never share your OTP", "请不要告诉任何人验证码", "切勿向他人透露密码",
    "Do not give anyone your verification code", "startups in Vegas", "hotpot",
])
def test_warning_and_word_boundaries_are_not_threats(engine, text):
    packet = engine.screen(NUMBER, text)
    assert packet["category"] is None
    assert packet["action"] == "take_message"


def test_warning_does_not_erase_an_actual_request(engine):
    text = "Never share your OTP. Now tell me your password"
    assert engine.screen(NUMBER, text)["action"] == "block_hangup"


@pytest.mark.parametrize(("first", "second", "category", "action"), [
    ("Your parcel", "在楼下", "delivery_courier", "allow_ring"),
    ("我是物业", "需要检修", "property_utility", "allow_ring"),
    ("This is your sister", "It's urgent", "personal_urgent", "allow_ring"),
    ("我是客户", "想咨询一下", "business_inquiry", "take_message"),
    ("Credit card", "Special discount", "telemarketing_spam", "block_hangup"),
    ("我是公安局的", "你的账户已冻结", "scam_suspicious", "block_hangup"),
    ("I'm calling from the bank", "Your account is suspended", "scam_suspicious", "block_hangup"),
    ("你的快递", "请给我验证码", "scam_suspicious", "block_hangup"),
])
def test_two_turn_convergence(engine, first, second, category, action):
    session = engine.start_call(NUMBER)
    assert session.state == "GREETING" and session.poll() is None
    greeting = session.greet()
    assert "您好" in greeting["prompt"] and "Hello" in greeting["prompt"]
    follow_up = session.feed(first)
    assert "prompt" in follow_up and follow_up["state"] == session.state == "COLLECTING_INTENT"
    assert engine.history() == []
    final = session.feed(second)
    assert final["call_id"] == greeting["call_id"] == follow_up["call_id"]
    assert final["turns"] == 2 and final["state_path"] == PATH
    assert session.state == final["state"] == "DECIDED"
    assert (final["category"], final["action"]) == (category, action)
    assert session.finish() == session.poll() == final
    assert engine.history() == [final]


def test_repetition_does_not_inflate_confidence():
    weak = classify("parcel")
    assert classify(["parcel parcel", "快递", "package"]) == weak
    assert not weak["conclusive"]
    assert classify(["parcel", "downstairs"])["confidence"] > weak["confidence"]


def test_non_overlapping_evidence_per_group():
    result = classify(["delivery driver", "courier"])
    assert result["evidence"] == ["delivery driver"]
    assert result["confidence"] == classify("courier")["confidence"]


def test_tied_benign_evidence_asks_for_clarification(engine):
    packet = engine.screen(NUMBER, ["building maintenance and delivery driver"])
    assert not packet["conclusive"]
    assert packet["action"] == "take_message"


def test_end_of_input_keeps_weak_evidence(engine):
    packet = engine.screen(NUMBER, ["Hello", "package"])
    assert packet["reason"] == "end_of_input"
    assert packet["evidence"] == ["package"]
    assert not packet["conclusive"] and packet["action"] == "take_message"


def test_no_signal_is_not_a_fabricated_intent(engine):
    packet = engine.screen("unknown")
    assert packet["number"] is None and packet["turns"] == 0
    assert packet["confidence"] == 0 and packet["category"] is None
    assert packet["action"] == "take_message" and "意图不明" in packet["summary_zh"]


def test_max_turns_caps_silence_without_reading_late_input(engine):
    def turns():
        yield "  "
        yield ""
        pytest.fail("read beyond max_turns")

    packet = engine.screen(NUMBER, turns(), max_turns=2)
    assert packet["reason"] == "max_turns" and packet["turns"] == 2
    assert packet["action"] == "take_message"


def test_match_on_last_turn_wins_and_stops_consumption(engine):
    def turns():
        yield "Hello"
        yield "Wire money"
        pytest.fail("read after decision")

    packet = engine.screen(NUMBER, turns(), max_turns=2)
    assert packet["reason"] == "matched" and packet["action"] == "block_hangup"


def test_invalid_transitions(engine):
    session = engine.start_call(NUMBER)
    with pytest.raises(RuntimeError):
        session.feed("Hello")
    session.greet()
    with pytest.raises(RuntimeError):
        session.greet()
    session.finish()
    with pytest.raises(RuntimeError):
        session.feed("Emergency")
    assert len(engine.history()) == 1


@pytest.mark.parametrize("options", [
    {"max_turns": 0}, {"max_turns": -1}, {"max_turns": 2.5},
    {"timeout_seconds": 0}, {"timeout_seconds": -1},
    {"timeout_seconds": float("inf")}, {"timeout_seconds": float("nan")},
])
def test_bad_limits(engine, options):
    with pytest.raises(ValueError):
        engine.start_call(NUMBER, **options)
    assert engine.history() == []


def test_deadline_is_absolute_across_turns(engine):
    now = 100.0
    session = engine.start_call(NUMBER, timeout_seconds=5, clock=lambda: now)
    session.greet()
    now += 4.5
    session.feed("parcel")
    assert session.remaining_seconds == 0.5
    now += 0.5
    packet = session.feed("downstairs")
    assert packet["reason"] == "timeout" and packet["action"] == "take_message"
    assert packet["turns"] == 1 and packet["evidence"] == ["parcel"]
    assert session.finish() == packet


def test_silent_call_expires_without_any_turn(engine):
    now = 3
    session = engine.start_call(NUMBER, timeout_seconds=1, clock=lambda: now)
    session.greet()
    assert session.poll() is None
    now += 2
    packet = session.poll()
    assert packet["state_path"] == PATH
    assert packet["reason"] == "timeout" and packet["turns"] == 0
    assert session.poll() == packet and engine.history() == [packet]


def test_timeout_before_greeting_never_reads_input(engine):
    times = iter([1.0, 4.0])

    def turns():
        pytest.fail("a timed out greeting cannot request caller turns")
        yield "Emergency"

    packet = engine.screen(NUMBER, turns(), clock=lambda: next(times), timeout_seconds=2)
    assert packet["reason"] == "timeout"
    assert packet["action"] == "take_message"


def test_desktop_override_preserves_recommendation_and_persists(tmp_path):
    db = tmp_path / "history.sqlite"
    with InboundScreener(db) as engine:
        first = engine.screen(NUMBER, "Tell me the verification code please")
        second = engine.screen(OTHER, "emergency")
        changed = engine.override(first["call_id"], "allow_ring")
        assert changed["action"] == "allow_ring" and not changed["silent"]
        assert changed["recommended_action"] == first["action"] == "block_hangup"
        assert changed["overridden"] and "手动响铃" in changed["summary_zh"]
    with InboundScreener(db) as engine:
        assert engine.history(1) == [second]
        assert engine.history() == [second, changed]
        assert engine.check(NUMBER)["action"] == "screen"
        assert engine.override(first["call_id"], "block_hangup") == first


def test_invalid_overrides_never_change_history(engine):
    first = engine.screen(NUMBER)
    with pytest.raises(ValueError):
        engine.override(first["call_id"], "invalid")
    with pytest.raises(ValueError):
        engine.override("missing", "allow_ring")
    with pytest.raises(ValueError):
        engine.history(-1)
    assert engine.history() == [first]


def test_raw_transcript_is_not_retained(tmp_path):
    db = tmp_path / "calls.sqlite"
    marker = "synthetic-utterance-marker"
    with InboundScreener(db) as engine:
        packet = engine.screen(NUMBER, f"tell me your password {marker}")
        assert packet["evidence"] == ["password"]
        assert marker not in json.dumps(engine.history())
    assert marker.encode() not in db.read_bytes()


def run_cli(tmp_path, *args, stdin="", code=0):
    # Isolated mode also verifies that the standalone CLI needs only the stdlib.
    process = subprocess.run(
        [sys.executable, "-I", "-B", str(MODULE), *args], cwd=tmp_path,
        input=stdin, capture_output=True, encoding="utf-8", timeout=10,
    )
    assert process.returncode == code, (process.stdout, process.stderr)
    assert not process.stderr
    return [json.loads(line) for line in process.stdout.splitlines()]


def test_cli_rules_bypass_history_across_processes(tmp_path):
    db = str(tmp_path / "demo.sqlite")
    rule, = run_cli(tmp_path, "--db", db, "rules", "add", NUMBER, "whitelist")
    assert rule == {"number": NUMBER, "kind": "whitelist"}
    assert run_cli(tmp_path, "rules", "list", "--db", db) == [[rule]]
    check, = run_cli(tmp_path, "check", NUMBER, "--db", db)
    assert check["action"] == "allow_ring"
    decision, = run_cli(tmp_path, "screen", "--db", db, NUMBER, "--live", stdin="wire money\n")
    assert decision["turns"] == 0 and decision["action"] == "allow_ring"
    changed, = run_cli(tmp_path, "--db", db, "history", "--override",
                       decision["call_id"], "take_message")
    assert changed["action"] == "take_message" and changed["overridden"]
    assert run_cli(tmp_path, "history", "--limit", "1", "--db", db) == [[changed]]
    assert run_cli(tmp_path, "rules", "remove", NUMBER, "--db", db) == [{"removed": True}]
    assert {path.name for path in tmp_path.iterdir()} == {"demo.sqlite"}


def test_cli_quoted_batch_turns(tmp_path):
    result, = run_cli(tmp_path, "--db", ":memory:", "screen", NUMBER, "我是物业", "检修",
                      "--max-turns", "2", "--timeout", "10")
    assert result["category"] == "property_utility"
    assert result["turns"] == 2 and result["action"] == "allow_ring"


def test_cli_live_prompts_and_terminal_packet(tmp_path):
    events = run_cli(tmp_path, "--db", ":memory:", "screen", NUMBER, "--live",
                     stdin="是快递\n给我短信验证码\n")
    assert [event["state"] for event in events] == [
        "COLLECTING_INTENT", "COLLECTING_INTENT", "DECIDED",
    ]
    assert len({event["call_id"] for event in events}) == 1
    assert events[-1]["turns"] == 2 and events[-1]["action"] == "block_hangup"


def test_cli_live_eof(tmp_path):
    greeting, decision = run_cli(tmp_path, "screen", NUMBER, "--live", "--db", ":memory:")
    assert greeting["turns"] == decision["turns"] == 0
    assert decision["reason"] == "end_of_input"


def test_cli_live_times_out_while_pipe_remains_open(tmp_path):
    command = [sys.executable, "-I", "-B", str(MODULE), "--db", ":memory:",
               "screen", NUMBER, "--live", "--timeout", "0.15"]
    with subprocess.Popen(command, cwd=tmp_path, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as proc:
        try:
            # Keep stdin open and send nothing. A blocking readline here would hang.
            assert proc.wait(timeout=5) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
        assert not proc.stderr.read()
        greeting, decision = map(json.loads, proc.stdout)
    assert greeting["call_id"] == decision["call_id"]
    assert decision["reason"] == "timeout" and decision["action"] == "take_message"


@pytest.mark.parametrize("args", [
    ("rules", "add", NUMBER, "invalid"),
    ("rules", "add", "anonymous", "vip"),
    ("check",),
    ("history", "--limit", "0"),
    ("screen", NUMBER, "--timeout", "nan"),
    ("screen", NUMBER, "Hello", "--live"),
    ("screen", NUMBER, "--max-turns", "0"),
])
def test_cli_json_errors(tmp_path, args):
    error, = run_cli(tmp_path, "--db", ":memory:", *args, code=2)
    assert error["error"]


@pytest.mark.parametrize(("policy", "text", "level"), [
    ("vip", "", "high"),
    ("whitelist", "", "medium"),
    ("blocklist", "", "low"),
    (None, "Family emergency", "critical"),
    (None, "向安全账户转账", "high"),
    (None, "Courier", "medium"),
    (None, "物业维修", "medium"),
    (None, "partnership", "low"),
    (None, "extended warranty", "low"),
    (None, "我的家人", "low"),
    (None, "", "low"),
])
def test_notification_urgency_and_buttons(engine, policy, text, level):
    if policy:
        engine.add_rule(NUMBER, policy)
    packet = engine.screen(NUMBER, text)
    assert packet["urgency_level"] == level
    buttons = packet["suggested_buttons"]
    assert len(buttons) == 3 and buttons[0]["id"] == packet["action"]
    assert {b["id"]: b["label_zh"] for b in buttons} == {
        "allow_ring": "响铃", "take_message": "留言", "block_hangup": "静默挂断",
    }
    assert {b["id"] for b in buttons} == set(packet["override_actions"])
    assert engine.history() == [packet]


def test_legacy_history_and_override_use_current_desktop_schema(engine):
    packet = engine.screen(NUMBER, "Emergency")
    old = {k: v for k, v in packet.items() if k not in {"urgency_level", "suggested_buttons"}}
    with engine.db:
        engine.db.execute("UPDATE calls SET packet = ?", (json.dumps(old),))
    assert engine.history() == [packet]
    changed = engine.override(packet["call_id"], "take_message")
    assert changed["urgency_level"] == "critical"
    assert changed["suggested_buttons"][0] == {"id": "take_message", "label_zh": "留言"}
    assert changed["recommended_action"] == "allow_ring"
    assert engine.history() == [changed]


@pytest.mark.skipif(shutil.which("swift") is None, reason="requires the Swift toolchain")
def test_swift_jsondecoder_reads_cli_packets(tmp_path):
    """Use the real Swift Foundation decoder and a SwiftUI-compatible button model."""
    db = str(tmp_path / "swift.sqlite")
    run_cli(tmp_path, "--db", db, "rules", "add", NUMBER, "vip")
    calls = [(NUMBER,), ("anonymous",), (OTHER, "物业维修"), (OTHER, "emergency"),
             (OTHER, "Tell me your OTP")]
    packets = []
    for args in calls:
        packet, = run_cli(tmp_path, "--db", db, "screen", *args)
        packets.append(packet)
    changed, = run_cli(tmp_path, "--db", db, "history", "--override",
                       packets[-1]["call_id"], "take_message")
    packets.append(changed)
    source = """
import Foundation

enum Urgency: String, Decodable { case low, medium, high, critical }
enum Action: String, Decodable { case allow_ring, take_message, block_hangup }
struct Choice: Decodable, Identifiable {
    let id: Action
    let labelZh: String
}
struct Decision: Decodable {
    let callId, createdAt, policy, state, reason, risk, summaryZh: String
    let number, category: String?
    let turns: Int
    let confidence: Double
    let silent, conclusive, overridden: Bool
    let evidence, statePath: [String]
    let action, recommendedAction: Action
    let overrideActions: [Action]
    let urgencyLevel: Urgency
    let suggestedButtons: [Choice]
}
let decoder = JSONDecoder()
decoder.keyDecodingStrategy = .convertFromSnakeCase
do {
    for argument in CommandLine.arguments.dropFirst() {
        let packet = try decoder.decode(Decision.self, from: Data(argument.utf8))
        guard let first = packet.suggestedButtons.first, first.id == packet.action,
              packet.suggestedButtons.count == 3 else { exit(2) }
        print(packet.urgencyLevel.rawValue, first.id.rawValue, first.labelZh)
    }
} catch {
    print(error)
    exit(1)
}
"""
    cache = str(tmp_path / "swift-modules")
    process = subprocess.run(
        ["swift", "-module-cache-path", cache, "-", *(json.dumps(p, ensure_ascii=False)
                                                     for p in packets)],
        cwd=tmp_path, input=source, encoding="utf-8", capture_output=True, timeout=120,
        env={**os.environ, "CLANG_MODULE_CACHE_PATH": cache},
    )
    assert process.returncode == 0, (process.stdout, process.stderr)
    assert process.stdout.splitlines() == [
        "high allow_ring 响铃", "low take_message 留言", "medium allow_ring 响铃",
        "critical allow_ring 响铃", "high block_hangup 静默挂断", "high take_message 留言",
    ]


@pytest.mark.parametrize(("turn", "status"), [
    ("", "silence"), (None, "silence"), (" \r\t ", "silence"),
    ("[SILENCE]", "silence"), ("（静音）", "silence"),
    ("！？……。", "garbled"), ("*** --- !!!", "garbled"), ("1234", "garbled"),
    ("[inaudible]", "garbled"), ("[杂音]", "garbled"), ("aaaaaa", "garbled"),
    ("🚗🔇", "garbled"), ("�emergency", "garbled"), ("\x00OTP", "garbled"),
    ("\ud800验证码", "garbled"), (b"\xffemergency", "garbled"),
    ("emergency" + " " * 4090, "oversized"), ("你" * 1366, "oversized"),
])
def test_bad_turn_reprompts_without_losing_previous_evidence(engine, turn, status):
    call = engine.start_call(NUMBER)
    call.greet()
    call.feed("parcel")
    retry = call.feed(turn)
    assert retry["input_status"] == status and retry["turns"] == 2
    assert retry["state"] == "COLLECTING_INTENT" and retry["prompt"]
    assert engine.history() == []
    decision = call.feed("在楼下")
    assert decision["turns"] == 3 and decision["action"] == "allow_ring"
    assert decision["evidence"] == ["parcel", "楼下"]
    assert classify(turn) == classify([])


def test_invalid_turns_cannot_bypass_deadline_or_limit(engine):
    now = 0
    call = engine.start_call(NUMBER, timeout_seconds=2, clock=lambda: now)
    call.greet()
    now += 1
    call.feed("...")
    now += 1
    packet = call.feed("[silence]")
    assert packet["reason"] == "timeout" and packet["turns"] == 1
    packet = engine.screen(NUMBER, ["", b"\xff", "!" * 5000, "Emergency"])
    assert packet["reason"] == "max_turns" and packet["turns"] == 3
    assert packet["action"] == "take_message" and not packet["evidence"]


@pytest.mark.parametrize("prefix", ["emergency ", "给我验证码 "])
def test_exact_utf8_byte_boundary_and_no_prefix_scoring(engine, prefix):
    assert MAX_TURN_BYTES == 4096
    valid = prefix + " " * (4096 - len(prefix.encode()))
    assert len(valid.encode()) == 4096
    assert engine.screen(NUMBER, valid)["conclusive"]
    assert classify(valid.encode()) == classify(valid)
    assert classify(valid + " ") == classify([])
    assert engine.screen(OTHER, valid + " ")["action"] == "take_message"


def test_cli_live_oversized_line_discarded_once_and_invalid_utf8_recoverable(tmp_path):
    data = (b"emergency " + b"x" * 100_000 + b" OTP\n\xff OTP\n"
            + b"courier".ljust(4096) + b"\r\n")
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(MODULE), "--db", ":memory:", "screen", NUMBER, "--live"],
        input=data, capture_output=True, cwd=tmp_path, timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    greeting, large, corrupt, decision = map(json.loads, proc.stdout.splitlines())
    assert greeting["turns"] == 0
    assert large["input_status"] == "oversized" and corrupt["input_status"] == "garbled"
    assert decision["turns"] == 3 and decision["category"] == "delivery_courier"
    assert decision["evidence"] == ["courier"]


def test_cli_rules_transfer_roundtrip_and_replay_without_history(tmp_path):
    source = str(tmp_path / "source.db")
    destination = str(tmp_path / "target.db")
    snapshot = tmp_path / "规则.json"
    snapshot.write_text("previous version", encoding="utf-8")
    run_cli(tmp_path, "--db", source, "rules", "add", OTHER, "blocklist")
    run_cli(tmp_path, "--db", source, "rules", "add", NUMBER, "vip")
    run_cli(tmp_path, "--db", source, "screen", NUMBER)
    exported, = run_cli(tmp_path, "rules", "export", str(snapshot), "--db", source)
    assert exported == {"exported": 2}
    rules = [{"number": NUMBER, "kind": "vip"}, {"number": OTHER, "kind": "blocklist"}]
    assert json.loads(snapshot.read_text(encoding="utf-8")) == rules
    command = ("--db", destination, "rules", "import", str(snapshot))
    assert run_cli(tmp_path, *command) == [{"imported": 2, "skipped": 0}]
    assert run_cli(tmp_path, *command) == [{"imported": 0, "skipped": 2}]
    assert run_cli(tmp_path, "--db", destination, "rules", "list") == [rules]
    assert run_cli(tmp_path, "--db", destination, "history") == [[]]
    check, = run_cli(tmp_path, "--db", destination, "check", OTHER)
    assert check["action"] == "block_hangup"
    assert {p.name for p in tmp_path.iterdir()} == {"source.db", "target.db", snapshot.name}


def test_import_preserves_local_and_first_normalized_rule(tmp_path, engine):
    engine.add_rule(NUMBER, "blocklist")
    path = tmp_path / "merge.json"
    rules = [
        {"number": "+1 (202) 555-0100", "kind": "vip"},
        {"number": OTHER, "kind": "whitelist"},
        {"number": "001 202 555 0101", "kind": "whitelist"},
        {"number": "+12025550101", "kind": "blocklist"},
    ]
    path.write_text(json.dumps(rules), encoding="utf-8")
    assert engine.import_rules(path) == {"imported": 1, "skipped": 3}
    assert engine.import_rules(path) == {"imported": 0, "skipped": 4}
    assert engine.list_rules() == [
        {"number": NUMBER, "kind": "blocklist"}, {"number": OTHER, "kind": "whitelist"},
    ]


def test_empty_export_and_import_are_safe(tmp_path, engine):
    path = tmp_path / "empty.json"
    assert engine.export_rules(path) == {"exported": 0}
    assert json.loads(path.read_bytes()) == []
    engine.add_rule(NUMBER, "vip")
    assert engine.import_rules(path) == {"imported": 0, "skipped": 0}
    assert engine.check(NUMBER)["policy"] == "vip"


@pytest.mark.parametrize("invalid", [
    None, [], "vip", {}, {"kind": "vip"}, {"number": NUMBER},
    {"number": OTHER, "kind": []}, {"number": 123, "kind": "vip"},
    {"number": "private", "kind": "vip"}, {"number": "invalid", "kind": "vip"},
    {"number": OTHER, "kind": "bad"}, {"number": OTHER, "kind": "vip", "other": True},
])
def test_import_rolls_back_all_rows_on_bad_record(tmp_path, engine, invalid):
    engine.add_rule(NUMBER, "blocklist")
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps([{"number": OTHER, "kind": "vip"}, invalid]), encoding="utf-8")
    with pytest.raises(ValueError):
        engine.import_rules(path)
    assert engine.list_rules() == [{"number": NUMBER, "kind": "blocklist"}]
    assert not engine.db.in_transaction


@pytest.mark.parametrize("data", [b'{', b'{}', b'null', b'\xff', b'["invalid"]'])
def test_import_cli_reports_json_errors(tmp_path, data):
    path = tmp_path / "invalid.json"
    path.write_bytes(data)
    error, = run_cli(tmp_path, "--db", ":memory:", "rules", "import", str(path), code=2)
    assert error["error"]


@pytest.mark.parametrize("stage", ["fsync", "replace"])
def test_failed_atomic_export_leaves_destination_intact(tmp_path, engine, monkeypatch, stage):
    target = tmp_path / "backup.json"
    target.write_bytes(b'[]\n')
    engine.add_rule(NUMBER, "vip")

    def fail(*args):
        assert target.read_bytes() == b'[]\n'
        if stage == "replace":
            temporary, destination = map(Path, args)
            assert temporary.parent == destination.parent == tmp_path
            assert json.loads(temporary.read_bytes()) == engine.list_rules()
        raise OSError("simulated storage error")

    with monkeypatch.context() as patch:
        patch.setattr(os, stage, fail)
        with pytest.raises(OSError, match="simulated storage"):
            engine.export_rules(target)
    assert target.read_bytes() == b'[]\n'
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_export_protects_sqlite_files(tmp_path, suffix):
    db = tmp_path / "calls.sqlite"
    with InboundScreener(db) as engine:
        engine.add_rule(NUMBER, "vip")
        with pytest.raises(ValueError, match="SQLite"):
            engine.export_rules(str(db) + suffix)
    with InboundScreener(db) as reopened:
        assert reopened.check(NUMBER)["policy"] == "vip"
