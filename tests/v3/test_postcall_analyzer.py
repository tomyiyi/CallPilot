"""End-to-end and format checks for the offline post-call analyzer."""

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from postcall_analyzer import (
    Turn, analyze, generate_ics, parse_transcript, render_markdown, webhook_payload,
)


NOW = "2026-12-31T21:15:00+08:00"  # Thursday, including year rollover
ZH = """来电人：订单号 A-413，快递单号 SF10008。费用是人民币1,230.50元。
客服：已确认预约，明天下午三点半。我会后天上午九点发给您确认邮件。
客户：请发送工单号 TK-377 的处理进度。"""
EN = """Caller: Please move my appointment from 2026-12-31 09:00 to 2027-01-02 10:45.
Assistant: Confirmed. Ticket ID: T-202, order #A012, tracking no. 1Z90.
Assistant: I'll email the receipt tomorrow at noon. Please bring ID."""
PAGE = "00000000-0000-4000-8000-000000000001"
SCRIPT = (Path(__file__).resolve().parents[2] / "engine" / "postcall_analyzer.py")


def cli(*args, text="", exit_code=0):
    run = subprocess.run([sys.executable, "-B", str(SCRIPT), *args], input=text,
                         capture_output=True, encoding="utf-8", timeout=10)
    assert run.returncode == exit_code, (run.stdout, run.stderr)
    assert run.stderr == ""
    assert len(run.stdout.splitlines()) == 1
    return json.loads(run.stdout)


def test_plain_bilingual_labels_and_blank_lines():
    assert parse_transcript("\ufeff  Caller: hello\r\n\n[00:03] 助手：您好！\nThanks") == [
        Turn("caller", "hello"), Turn("assistant", "您好！", "00:03"), Turn("unknown", "Thanks")]


def test_plain_iso_prefix_timestamp_is_preserved():
    turns = parse_transcript("2026-12-31T13:00:00Z Caller: Tomorrow at 3pm")
    assert turns == [Turn("caller", "Tomorrow at 3pm", "2026-12-31T13:00:00Z")]


def test_jsonl_auto_detect_and_preserve_speaker_timestamp():
    rows = ('\n{"speaker":"客户","text":"好的","timestamp":2.5}\n'
            '{"role":"Assistant","content":"Done.","timestamp":"2026-01-01T12:00:00Z"}')
    assert parse_transcript(rows) == [
        Turn("caller", "好的", 2.5), Turn("assistant", "Done.", "2026-01-01T12:00:00Z")]


@pytest.mark.parametrize("invalid", [
    "{", "[]", '{"text":"Hi"}', '{"speaker":"bot","text":"Hi"}',
    '{"speaker":"assistant","text":123}', '{"speaker":"caller","text":"hi","timestamp":{}}',
])
def test_invalid_jsonl_reports_source_line(invalid):
    with pytest.raises(ValueError, match="line 3"):
        parse_transcript('{"speaker":"caller","text":"Hello"}\n\n' + invalid,
                        format="jsonl", strict=True)


def test_malformed_jsonl_lines_are_skipped_gracefully():
    rows = ('{"speaker":"caller","text":"First"}\n'
            '{bad json\n'
            '[]\n'
            '{"speaker":"unknown","text":"skip"}\n'
            '{"speaker":"assistant","text":"Second"}')
    assert parse_transcript(rows, format="jsonl") == [
        Turn("caller", "First"), Turn("assistant", "Second")]
    data = analyze(rows, format="jsonl")
    assert data["turn_count"] == 2 and data["outcome"] == "unresolved"


def test_empty_call_is_unresolved():
    data = analyze(" \n")
    assert data["outcome"] == "unresolved" and data["turn_count"] == 0
    assert data["reference_time"] is data["appointment"] is None
    assert data["actions"] == data["references"] == data["amounts"] == []


def test_mandarin_end_to_end():
    data = analyze(ZH, now=NOW)
    assert data["turn_count"] == 3 and data["outcome"] == "confirmed"
    assert data["appointment"] == {"start": "2027-01-01T15:30:00+08:00", "raw": "明天下午三点半",
                                   "speaker": "assistant"}
    assert data["references"] == [{"type": "order", "id": "A-413"},
                                  {"type": "tracking", "id": "SF10008"},
                                  {"type": "ticket", "id": "TK-377"}]
    assert data["amounts"] == [{"currency": "CNY", "amount": "1230.50"}]
    assert data["promises"] == [{"speaker": "assistant", "text": "我会后天上午九点发给您确认邮件",
                                 "raw": "后天上午九点", "due": "2027-01-02T09:00:00+08:00"}]
    assert [action["owner"] for action in data["actions"]] == ["assistant", "assistant"]
    assert data["booking_record"] == {
        "title": "Appointment",
        "scheduled_at": "2027-01-01T15:30:00+08:00",
        "reference_id": "A-413",
        "status_zh": "已确认",
        "notes": "Appointment phrase: 明天下午三点半\nPromises: 我会后天上午九点发给您确认邮件\nFollow-up: 我会后天上午九点发给您确认邮件 | 请发送工单号 TK-377 的处理进度",
        "has_ics": True,
    }


def test_english_end_to_end():
    data = analyze(EN, now=NOW)
    assert data["outcome"] == "rescheduled"
    assert data["appointment"]["start"] == "2027-01-02T10:45:00+08:00"
    assert data["references"] == [{"type": "ticket", "id": "T-202"},
                                  {"type": "order", "id": "A012"},
                                  {"type": "tracking", "id": "1Z90"}]
    assert data["actions"] == [
        {"owner": "assistant", "text": "I'll email the receipt tomorrow at noon",
         "due": "2027-01-01T12:00:00+08:00"},
        {"owner": "caller", "text": "Please bring ID", "due": None}]
    assert len(data["promises"]) == 1
    assert data["booking_record"]["status_zh"] == "已改期"
    assert data["booking_record"]["reference_id"] == "A012"
    assert data["booking_record"]["has_ics"] is True


def test_reschedule_overrides_earlier_proposed_time():
    transcript = ("Assistant: We can meet tomorrow at 2 PM.\n"
                  "Caller: Please reschedule that appointment to next Monday at 4:30 PM.\n"
                  "Assistant: Confirmed.")
    data = analyze(transcript, now=NOW)
    assert data["outcome"] == "rescheduled"
    assert data["appointment"]["start"] == "2027-01-04T16:30:00+08:00"
    assert data["booking_record"]["scheduled_at"] == "2027-01-04T16:30:00+08:00"


def test_multiple_currency_amounts_are_retained_in_call_order():
    data = analyze("Order 123. CNY 88.50, USD 14.25, then 9.00元 and $2.", now=NOW)
    assert data["amounts"] == [
        {"currency": "CNY", "amount": "88.50"},
        {"currency": "USD", "amount": "14.25"},
        {"currency": "CNY", "amount": "9.00"},
        {"currency": "USD", "amount": "2.00"},
    ]


def test_booking_record_for_callback_has_no_ics():
    record = analyze("Assistant: I'll call you back tomorrow at 4 pm.", now=NOW)["booking_record"]
    assert record == {
        "title": "Callback", "scheduled_at": None, "reference_id": None,
        "status_zh": "待回电",
        "notes": "Promises: I'll call you back tomorrow at 4 pm\nFollow-up: I'll call you back tomorrow at 4 pm",
        "has_ics": False,
    }


@pytest.mark.parametrize("text, expected", [
    ("明天下午3点", "2027-01-01T15:00:00"),
    ("今天上午十点零五分", "2026-12-31T10:05:00"),
    ("明早七点一刻", "2027-01-01T07:15:00"),
    ("明晚八点半", "2027-01-01T20:30:00"),
    ("后天中午十二点", "2027-01-02T12:00:00"),
    ("下周一下午两点三刻", "2027-01-04T14:45:00"),
    ("周日上午九点", "2027-01-03T09:00:00"),
    ("两天后下午3:05", "2027-01-02T15:05:00"),
    ("1月3号上午8点", "2027-01-03T08:00:00"),
    ("2028年2月29日晚上十点", "2028-02-29T22:00:00"),
    ("tomorrow afternoon at 3", "2027-01-01T15:00:00"),
    ("at 3 pm tomorrow", "2027-01-01T15:00:00"),
    ("today at 3", "2026-12-31T03:00:00"),
    ("today at midnight", "2026-12-31T00:00:00"),
    ("tomorrow at noon", "2027-01-01T12:00:00"),
    ("the day after tomorrow at 12:01 a.m.", "2027-01-02T00:01:00"),
    ("tomorrow 12 pm", "2027-01-01T12:00:00"),
    ("next Monday at 11:55 PM", "2027-01-04T23:55:00"),
    ("Friday, at 4:15 pm", "2027-01-01T16:15:00"),
    ("in 3 days at 05:12:33", "2027-01-03T05:12:33"),
    ("2027-05-10T23:30:00Z", "2027-05-11T07:30:00"),
    ("2027-05-10T23:30:00-04:00", "2027-05-11T11:30:00"),
    ("2027-05-10 01:45", "2027-05-10T01:45:00"),
])
def test_dates_and_times_in_shanghai(text, expected):
    event = analyze(text, now=NOW)["appointment"]
    assert event["start"] == expected + "+08:00"


def test_jsonl_date_anchor_rolls_over_local_midnight():
    text = ('{"speaker":"caller","timestamp":"2026-08-11T15:59Z","text":"Please send details tomorrow."}\n'
            '{"speaker":"assistant","timestamp":"2026-08-11T16:01Z","text":"已预约明天下午3点。"}')
    data = analyze(text)
    assert data["reference_time"] == "2026-08-11T23:59:00+08:00"
    assert data["actions"][0]["due"] == "2026-08-12"
    assert data["appointment"]["start"] == "2026-08-13T15:00:00+08:00"


def test_explicit_datetime_overrides_transcript():
    data = analyze("[2025-01-01] Caller: Tomorrow at noon", timezone="UTC",
                   now=datetime(2026, 3, 2, 23, tzinfo=timezone.utc))
    assert data["appointment"]["start"] == "2026-03-03T12:00:00+00:00"


@pytest.mark.parametrize("timestamp", [1767225600, 1767225600000])
def test_epoch_time_in_jsonl(timestamp):
    text = json.dumps({"speaker": "assistant", "timestamp": timestamp, "text": "今天上午十点"})
    assert analyze(text)["appointment"]["start"] == "2026-01-01T10:00:00+08:00"


def test_epoch_time_as_string_in_jsonl():
    text = json.dumps({"speaker": "assistant", "timestamp": "1767225600", "text": "今天上午十点"})
    assert analyze(text)["appointment"]["start"] == "2026-01-01T10:00:00+08:00"


def test_elapsed_timestamp_does_not_fabricate_a_date():
    data = analyze('{"speaker":"caller","timestamp":3.5,"text":"明天下午3点"}')
    assert data["appointment"]["start"] is None
    assert "明天下午3点" in data["warnings"][0]
    with pytest.raises(ValueError, match="resolved date"):
        generate_ics(data)


@pytest.mark.parametrize("text", ["2026-02-29 at 13:00", "明天25点", "tomorrow 10:60", "tomorrow at 17pm"])
def test_invalid_time_cannot_be_exported(text):
    data = analyze(text, now=NOW)
    assert data["warnings"] and data["appointment"]["start"] is None
    with pytest.raises(ValueError):
        generate_ics(data)


@pytest.mark.parametrize("text,expected", [
    ("好，预约成功。", "confirmed"), ("Confirmed, see you then!", "confirmed"),
    ("改期到下周二上午9点，好的", "rescheduled"), ("It was rescheduled. Confirmed.", "rescheduled"),
    ("No thanks, I'm not interested.", "declined"), ("我不需要预约了。", "declined"),
    ("麻烦明天再给我回电", "callback_needed"), ("Please call me back.", "callback_needed"),
    ("ยัง", "unresolved"), ("It is not yet confirmed", "unresolved"),
    ("预约尚未确认", "unresolved"), ("Can you confirm the appointment?", "unresolved"),
])
def test_outcomes(text, expected):
    assert analyze(text, now=NOW)["outcome"] == expected


def test_cancelled_slot_does_not_leak_into_calendar():
    data = analyze("Assistant: Appointment confirmed for tomorrow at 3pm.\nCaller: Cancel it.\nAssistant: OK.", now=NOW)
    assert data["outcome"] == "declined" and data["appointment"] is None
    with pytest.raises(ValueError):
        generate_ics(data)


def test_correction_reuses_the_day():
    data = analyze("预约明天下午三点。改到下午四点半。", now=NOW)
    assert data["outcome"] == "rescheduled"
    assert data["appointment"]["start"] == "2027-01-01T16:30:00+08:00"


def test_reschedule_unspecified_drops_the_old_date():
    data = analyze("Confirmed tomorrow at 1pm. Please reschedule.", now=NOW)
    assert data["outcome"] == "rescheduled" and data["appointment"] is None


def test_explicitly_pending_after_confirmation():
    data = analyze("明天下午三点确定。预约待确认。", now=NOW)
    assert data["outcome"] == "unresolved"
    assert "STATUS:TENTATIVE" in generate_ics(data)


@pytest.mark.parametrize("text", [
    "Assistant: I'll call you back tomorrow at 4 pm.", "客服：我会明天下午四点给您回电。",
])
def test_callback_is_not_an_appointment(text):
    data = analyze(text, now=NOW)
    assert data["outcome"] == "callback_needed" and data["appointment"] is None
    assert data["promises"][0]["due"] == "2027-01-01T16:00:00+08:00"
    assert data["actions"][0]["owner"] == "assistant"


def test_callback_promise_does_not_replace_confirmed_booking_outcome():
    data = analyze("Appointment confirmed for tomorrow at 2pm. I'll call you back tonight.", now=NOW)
    assert data["outcome"] == "confirmed"
    assert data["appointment"]["start"] == "2027-01-01T14:00:00+08:00"


def test_do_not_schedule_negative_tasks():
    data = analyze("Don't call me back. 不要再打电话。", now=NOW)
    assert data["actions"] == data["promises"] == []
    assert data["outcome"] != "callback_needed"


def test_promise_after_dotted_meridiem_does_not_move_booking():
    data = analyze("Appointment confirmed for tomorrow at 3:15 p.m. I'll send a receipt by 6pm.", now=NOW)
    assert data["appointment"]["start"] == "2027-01-01T15:15:00+08:00"
    assert data["promises"][0]["due"] == "2026-12-31T18:00:00+08:00"


def test_promise_date_precedes_the_commitment():
    data = analyze("客服：明天下午三点我会发送发票。", now=NOW)
    assert data["appointment"] is None
    assert data["promises"][0]["due"] == "2027-01-01T15:00:00+08:00"


def test_followup_request_is_not_a_promise():
    data = analyze("Caller: Could you send a copy by 2027-01-02?", now=NOW)
    assert not data["promises"] and data["appointment"] is None
    assert data["actions"] == [{"owner": "assistant", "text": "Could you send a copy by 2027-01-02",
                                "due": "2027-01-02"}]


def test_dates_in_background_information_are_not_bookings():
    assert analyze("The warranty expires on 2027-01-03.")["appointment"] is None
    assert analyze("这个产品是2026年3月4日生产的。")["appointment"] is None


def test_reference_dedup_by_type_and_case():
    data = analyze("Order number is A-098. 订单编号 a-098。运单号 A-098。工单号：９９００１。")
    assert data["references"] == [{"type": "order", "id": "A-098"},
                                  {"type": "tracking", "id": "A-098"},
                                  {"type": "ticket", "id": "99001"}]


def test_ordinary_numbers_not_money_or_identifiers():
    data = analyze("Your order is confirmed. 12345 items. Ticket pending. 2027-01-02 10:30.")
    assert not data["references"] and not data["amounts"]


def test_mixed_money_decimal_format_and_duplicates():
    data = analyze("￥１２３．４０；123.40元，$1,200.50; 34美元, 12 USD. RMB 9, CNY 9, 27 yuan, 40 dollars.")
    assert [(a["currency"], a["amount"]) for a in data["amounts"]] == [
        ("CNY", "123.40"), ("USD", "1200.50"), ("USD", "34.00"), ("USD", "12.00"),
        ("CNY", "9.00"), ("CNY", "27.00"), ("USD", "40.00")]


def test_exact_cents_for_large_values():
    assert analyze("$12345678901234567890.01")["amounts"][0]["amount"] == "12345678901234567890.01"


def test_markdown_includes_each_detail_once_and_escapes_input():
    recap = analyze(ZH + "\nCaller: Please send **plan** to <all>.", now=NOW)
    card = render_markdown(recap)
    assert card.startswith("## Post-call recap")
    for detail in ("confirmed", "2027-01-01 15:30", "SF10008", "CNY 1230.50", "Follow-up", "2027-01-02 09:00"):
        assert detail in card
    assert card.count("确认邮件") == 1
    assert r"\*\*plan\*\*" in card and "<all>" not in card


def test_ics_utc_converts_across_dates_and_uses_real_end_time():
    data = analyze("Confirmed 2027-01-01 00:05", now=NOW)
    ics = generate_ics(data, timezone="UTC", duration=75)
    assert ics.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:")
    assert "DTSTAMP:20261231T131500Z\r\n" in ics
    assert "DTSTART:20261231T160500Z\r\nDTEND:20261231T172000Z" in ics
    assert "TZID=" not in ics and "VTIMEZONE" not in ics
    assert ics.endswith("END:VEVENT\r\nEND:VCALENDAR\r\n")


def test_ics_shanghai_declares_zone_and_no_z_on_local_times():
    ics = generate_ics(analyze(EN, now=NOW))
    assert "BEGIN:VTIMEZONE\r\nTZID:Asia/Shanghai\r\nBEGIN:STANDARD" in ics
    assert "TZOFFSETTO:+0800" in ics
    assert "END:VTIMEZONE\r\nBEGIN:VEVENT" in ics
    assert "DTSTART;TZID=Asia/Shanghai:20270102T104500\r\n" in ics
    assert "DTEND;TZID=Asia/Shanghai:20270102T111500\r\n" in ics
    assert "STATUS:CONFIRMED" in ics


def test_ics_all_day_exclusive_end_no_timezone_shift():
    data = analyze("Confirmed appointment 2028-02-29", now=NOW)
    assert data["appointment"]["start"] == "2028-02-29"
    ics = generate_ics(data, timezone="UTC")
    assert "DTSTART;VALUE=DATE:20280229\r\nDTEND;VALUE=DATE:20280301" in ics
    assert "TZID" not in ics


def test_ics_escaped_text_and_no_property_injection():
    ics = generate_ics(analyze("2027-01-02 13:15"), summary="A,B;C\\D\nE", location="A:1;2,3",
                       description="one\r\nEND:VEVENT\rBEGIN:VALARM\x00\nthree")
    unfolded = ics.replace("\r\n ", "")
    assert r"SUMMARY:A\,B\;C\\D\nE" in unfolded
    assert r"LOCATION:A:1\;2\,3" in unfolded
    assert r"DESCRIPTION:one\nEND:VEVENT\nBEGIN:VALARM\nthree" in unfolded
    assert unfolded.count("\r\nEND:VEVENT") == 1
    assert "\r\nBEGIN:VALARM" not in unfolded and "\x00" not in unfolded


@pytest.mark.parametrize("title", ["x" * 67, "x" * 68, "x" * 142, "会面🌏" * 80, "a" * 66 + "中🙂" * 120])
def test_ics_folding_uses_utf8_octets_and_round_trips(title):
    ics = generate_ics(analyze(ZH, now=NOW), summary=title)
    assert "\n" not in ics.replace("\r\n", "") and "\r" not in ics.replace("\r\n", "")
    assert all(len(line.encode("utf-8")) <= 75 for line in ics.split("\r\n"))
    assert "SUMMARY:" + title + "\r\n" in ics.replace("\r\n ", "")
    if len(title.encode()) > 67:
        assert "\r\n " in ics.split("SUMMARY:")[1].split("DESCRIPTION:")[0]


def test_uid_reproducible_unique_and_stable_across_exports():
    def uid(text, call_id=None, zone="UTC"):
        event = generate_ics(analyze(text, now=NOW, call_id=call_id), timezone=zone)
        match = re.search(r"\r\nUID:([0-9a-f-]+)@postcall.local\r\n", event)
        return uuid.UUID(match[1])

    assert uid(ZH) == uid(ZH, zone="Asia/Shanghai")
    assert uid(ZH) != uid(EN)
    assert uid(ZH, "abc") == uid(EN, "abc") != uid(ZH, "other")


def test_analyze_assigns_stable_call_id_when_source_has_none():
    first = analyze(ZH, now=NOW)
    second = analyze(ZH, now=NOW)
    assert first["call_id"] == second["call_id"]
    assert uuid.UUID(first["call_id"])


def test_explicit_call_id_is_preserved():
    assert analyze("", call_id="desktop-call-17")["call_id"] == "desktop-call-17"


@pytest.mark.parametrize("invalid", [0, -5, 1.2, True])
def test_bad_duration_rejected(invalid):
    with pytest.raises(ValueError, match="duration"):
        generate_ics(analyze(EN, now=NOW), duration=invalid)


def test_no_invitation_for_a_promise_only():
    with pytest.raises(ValueError):
        generate_ics(analyze("I'll send a copy tomorrow.", now=NOW))


def test_feishu_interactive_card_schema():
    payload = webhook_payload(analyze(ZH, now=NOW), "feishu")
    assert set(payload) == {"msg_type", "card"} and payload["msg_type"] == "interactive"
    assert payload["card"]["header"]["title"] == {"tag": "plain_text", "content": "Post-call recap"}
    div, = payload["card"]["elements"]
    assert div["tag"] == "div" and div["text"]["tag"] == "lark_md"
    assert "A-413" in div["text"]["content"] and "确认邮件" in div["text"]["content"]


def test_wecom_markdown_body_schema():
    recap = analyze(EN, now=NOW)
    assert webhook_payload(recap, "wecom") == {
        "msgtype": "markdown", "markdown": {"content": render_markdown(recap)}}


def test_notion_create_page_schema():
    body = webhook_payload(analyze(ZH, now=NOW), "notion", page_id=PAGE.replace("-", ""))
    assert body["parent"] == {"type": "page_id", "page_id": PAGE}
    title, = body["properties"]["title"]["title"]
    assert title == {"type": "text", "text": {"content": "Post-call recap · confirmed"}}
    child, = body["children"]
    assert child["object"] == "block" and child["type"] == "paragraph"
    rich, = child["paragraph"]["rich_text"]
    assert rich["type"] == "text" and "SF10008" in rich["text"]["content"]
    assert "**Outcome**" not in rich["text"]["content"]


def test_platform_size_limits_preserve_valid_utf8():
    data = analyze("请发送" + "日程📆" * 3000)
    wecom = webhook_payload(data, "wecom")["markdown"]["content"]
    feishu = webhook_payload(data, "feishu")["card"]["elements"][0]["text"]["content"]
    for content, limit in [(wecom, 4096), (feishu, 4000)]:
        assert len(content.encode("utf-8")) <= limit and content.endswith("…") and "�" not in content
    chunks = webhook_payload(data, "notion", page_id=PAGE)["children"]
    assert 1 < len(chunks) <= 100
    assert all(len(c["paragraph"]["rich_text"][0]["text"]["content"]) <= 1000 for c in chunks)


@pytest.mark.parametrize("platform,page_id", [("notion", None), ("notion", "bad"), ("unknown", None)])
def test_invalid_destinations_fail(platform, page_id):
    with pytest.raises(ValueError):
        webhook_payload(analyze(""), platform, page_id=page_id)


def test_cli_json_from_standard_input():
    data = cli("analyze", "--now", NOW, text=ZH)
    expected = analyze(ZH, now=NOW)
    assert data == {**expected, "markdown": render_markdown(expected)}


def test_cli_json_outputs_decode_with_swift_jsondecoder(tmp_path):
    swift = shutil.which("swift")
    if swift is None:
        pytest.skip("Swift is not installed")
    decoder = tmp_path / "decode_json.swift"
    decoder.write_text(r'''
import Foundation

indirect enum JSONValue: Decodable {
    case null
    case bool(Bool)
    case number(Double)
    case string(String)
    case array([JSONValue])
    case object([String: JSONValue])

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() { self = .null; return }
        if let value = try? container.decode(Bool.self) { self = .bool(value); return }
        if let value = try? container.decode(Double.self) { self = .number(value); return }
        if let value = try? container.decode(String.self) { self = .string(value); return }
        if let value = try? container.decode([JSONValue].self) { self = .array(value); return }
        self = .object(try container.decode([String: JSONValue].self))
    }
}

let data = FileHandle.standardInput.readDataToEndOfFile()
_ = try JSONDecoder().decode(JSONValue.self, from: data)
''', encoding="utf-8")
    swift_cache = tmp_path / "swift-module-cache"
    swift_cache.mkdir()
    commands = [
        ["analyze", "--now", NOW],
        ["ics", "--now", NOW, "--ics-timezone", "UTC"],
        ["webhook", "--platform", "feishu", "--now", NOW],
    ]
    for command in commands:
        produced = subprocess.run([sys.executable, "-B", str(SCRIPT), *command], input=EN.encode("utf-8"),
                                  capture_output=True, timeout=10)
        assert produced.returncode == 0, produced.stderr.decode("utf-8", "replace")
        decoded = subprocess.run([swift, "-module-cache-path", str(swift_cache), str(decoder)],
                                 input=produced.stdout, capture_output=True, timeout=30,
                                 env={**os.environ, "CLANG_MODULE_CACHE_PATH": str(swift_cache),
                                      "SWIFT_MODULECACHE_PATH": str(swift_cache)})
        assert decoded.returncode == 0, decoded.stderr.decode("utf-8", "replace")


def test_cli_jsonl_file_and_deterministic_ics_bytes(tmp_path):
    source, target = tmp_path / "call.jsonl", tmp_path / "invite.ics"
    source.write_text('{"speaker":"assistant","timestamp":"2026-12-31T09:00Z","text":"明天下午三点确认"}',
                      encoding="utf-8-sig")
    body = cli("ics", str(source), "--ics-timezone", "UTC", "--summary", "门诊", "--output", str(target))
    assert body["output"] == str(target) and target.read_bytes() == body["ics"].encode("utf-8")
    assert "DTSTART:20270101T070000Z\r\n" in body["ics"]
    assert body["ics"] == cli("ics", "-i", str(source), "--ics-timezone", "UTC", "--summary", "门诊")["ics"]


@pytest.mark.parametrize("platform", ["feishu", "wecom", "notion"])
def test_cli_webhook_has_no_extra_envelope(platform):
    body = cli("webhook", "--platform", platform, "--page-id", PAGE, "--now", NOW, text=EN)
    assert body == webhook_payload(analyze(EN, now=NOW), platform, page_id=PAGE)


@pytest.mark.parametrize("args,text", [
    (["ics"], "Hello."), (["webhook", "--platform", "notion"], ZH),
    (["analyze", "--now", "invalid"], EN), (["analyze", "--tz", "invalid"], EN),
    (["other"], ""),
])
def test_cli_json_errors(args, text):
    assert cli(*args, text=text, exit_code=2)["error"]


def test_cli_skips_malformed_jsonl_and_still_returns_json():
    text = '{bad\n{"speaker":"assistant","text":"Confirmed."}'
    result = cli("analyze", "--format", "jsonl", text=text)
    assert result["turn_count"] == 1 and result["outcome"] == "confirmed"


def test_cli_failed_export_preserves_existing_file(tmp_path):
    dest = tmp_path / "old.ics"
    dest.write_bytes(b"prior")
    cli("ics", "-o", str(dest), text="No thanks", exit_code=2)
    assert dest.read_bytes() == b"prior"


def test_cli_does_not_overwrite_input_transcript(tmp_path):
    source = tmp_path / "call.txt"
    source.write_text("Confirmed tomorrow at 3pm", encoding="utf-8")
    result = cli("ics", str(source), "--now", NOW, "-o", str(source), exit_code=2)
    assert "overwrite" in result["error"]
    assert source.read_text() == "Confirmed tomorrow at 3pm"


@pytest.mark.parametrize("phrase,expected", [
    ("I'll call you back in 30 minutes", "2026-12-31T21:45:00"),
    ("We'll call you back in three hours", "2027-01-01T00:15:00"),
    ("我会两个小时后给您回个电话", "2026-12-31T23:15:00"),
    ("我会半小时后回拨", "2026-12-31T21:45:00"),
    ("我会在45分钟后回电", "2026-12-31T22:00:00"),
])
def test_elapsed_deadline_uses_reference_clock(phrase, expected):
    data = analyze(phrase, now=NOW)
    assert data["outcome"] == "callback_needed" and data["appointment"] is None
    assert data["promises"][0]["due"] == expected + "+08:00"


@pytest.mark.parametrize("phrase", ["Call me back, tomorrow at 3pm.", "明天下午三点，请给我回电。"])
def test_callback_pause_keeps_due_time(phrase):
    data = analyze("Caller: " + phrase, now=NOW)
    assert data["appointment"] is None
    assert data["actions"][0]["owner"] == "assistant"
    assert data["actions"][0]["due"] == "2027-01-01T15:00:00+08:00"
    assert data["promises"] == []


@pytest.mark.parametrize("phrase", ["Your refund is 15 dollars.", "I called about an issue with order AB123.",
                                     "The call is booked for tomorrow at 2pm."])
def test_nouns_do_not_create_action_items(phrase):
    assert analyze(phrase, now=NOW)["actions"] == []


def test_passive_delivery_promise():
    data = analyze("The order will be shipped tomorrow by 5pm.", now=NOW)
    assert data["appointment"] is None
    assert data["promises"][0]["due"] == "2027-01-01T17:00:00+08:00"


def test_honorific_confirmation_with_follow_up():
    data = analyze("客服：已为您预约明天下午三点，请携带证件。", now=NOW)
    assert data["outcome"] == "confirmed" and data["appointment"]["start"] == "2027-01-01T15:00:00+08:00"
    assert data["actions"] == [{"owner": "caller", "text": "请携带证件", "due": None}]


def test_separate_booking_and_promise_in_one_sentence():
    data = analyze("预约已确认，明天下午三点，我会后天中午发短信。", now=NOW)
    assert data["appointment"]["start"] == "2027-01-01T15:00:00+08:00"
    assert data["promises"][0]["due"] == "2027-01-02T12:00:00+08:00"


def test_confirmation_question_is_not_final():
    assert analyze("Is my appointment confirmed for tomorrow?", now=NOW)["outcome"] == "unresolved"


def test_utc_suffix_and_millisecond_precision():
    for clock in ("23:15 UTC", "23:15:00.010Z"):
        data = analyze("Confirmed on 2027-02-15 " + clock)
        assert data["appointment"]["start"] == "2027-02-16T07:15:00+08:00"
