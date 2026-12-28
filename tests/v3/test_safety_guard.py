"""Unit tests for the dependency-free outbound safety guard."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

from safety_guard import (
    CallDecision,
    GuardConfig,
    InvalidPhoneNumber,
    SafetyGuard,
    detect_sensitive_intent,
    normalize_e164,
)


UTC = timezone.utc


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def make_guard(tmp_path, **kwargs) -> SafetyGuard:
    defaults = {
        "database_path": tmp_path / "guard.sqlite3",
        "timezone": "America/New_York",
        "quiet_hours_enabled": False,
        "cooldown_minutes": 30,
    }
    defaults.update(kwargs)
    return SafetyGuard(GuardConfig(**defaults))


def test_normalize_e164_formatted_us_number():
    assert normalize_e164("+1 (555) 123-4567") == "+15551234567"


def test_normalize_e164_international_00_prefix():
    assert normalize_e164("00 44 20 7946 0958") == "+442079460958"


def test_normalize_e164_local_number_with_country_code():
    assert normalize_e164("555 123 4567", "1") == "+15551234567"


def test_normalize_e164_removes_national_trunk_prefix():
    assert normalize_e164("020 7946 0958", "44") == "+442079460958"


def test_normalize_e164_requires_country_for_local_number():
    with pytest.raises(InvalidPhoneNumber):
        normalize_e164("5551234567")


@pytest.mark.parametrize("value", ["", "+", "+0123456789", "+1555", "+1234567890123456", "+1-555-abc-4567", "+1 555 123 4567 x9"])
def test_normalize_e164_rejects_malformed_values(value):
    with pytest.raises(InvalidPhoneNumber):
        normalize_e164(value)


def test_config_rejects_bad_quiet_time():
    with pytest.raises(ValueError):
        GuardConfig(quiet_hours_start="25:00")


def test_config_rejects_negative_quota():
    with pytest.raises(ValueError):
        GuardConfig(max_calls_per_day=-1)


def test_check_call_returns_structured_decision(tmp_path):
    guard = make_guard(tmp_path)
    decision = guard.check_call("+15551234567")
    assert isinstance(decision, CallDecision)
    assert decision.allowed is True
    assert decision["normalized_number"] == "+15551234567"
    assert decision.to_dict()["blocked"] is False


def test_quiet_hours_overnight_start_is_blocked(tmp_path):
    guard = make_guard(
        tmp_path,
        timezone="America/New_York",
        quiet_hours_enabled=True,
        quiet_hours_start="21:30",
        quiet_hours_end="08:30",
    )
    decision = guard.check_call("+15551234567", now=instant("2025-01-15T03:00:00Z"))
    assert decision.reason == "quiet_hours"
    assert decision.quiet_hours is True


def test_quiet_hours_overnight_end_is_blocked(tmp_path):
    guard = make_guard(
        tmp_path,
        timezone="America/New_York",
        quiet_hours_enabled=True,
        quiet_hours_start="21:30",
        quiet_hours_end="08:30",
    )
    # 03:00 local is within the overnight interval on the local date.
    decision = guard.check_call("+15551234567", now=instant("2025-01-15T13:30:00Z"))
    assert decision.reason == "allowed"
    decision = guard.check_call("+15551234567", now=instant("2025-01-15T12:00:00Z"))
    assert decision.reason == "quiet_hours"


def test_quiet_hours_boundary_start_is_inclusive(tmp_path):
    guard = make_guard(tmp_path, quiet_hours_start="21:30", quiet_hours_end="08:30", quiet_hours_enabled=True)
    assert guard.check_call("+15551234567", now=instant("2025-01-16T02:30:00Z")).quiet_hours


def test_quiet_hours_boundary_end_is_exclusive(tmp_path):
    guard = make_guard(tmp_path, quiet_hours_start="21:30", quiet_hours_end="08:30", quiet_hours_enabled=True)
    assert not guard.check_call("+15551234567", now=instant("2025-01-16T13:30:00Z")).quiet_hours


def test_weekend_quiet_hours_override(tmp_path):
    guard = make_guard(
        tmp_path,
        quiet_hours_enabled=True,
        quiet_hours_weekend_override=True,
        quiet_hours_start="21:30",
        quiet_hours_end="08:30",
    )
    # Saturday 01:00 New York.
    result = guard.check_call("+15551234567", now=instant("2025-01-18T06:00:00Z"))
    assert result.allowed
    assert not result.quiet_hours


def test_holiday_quiet_hours_override(tmp_path):
    guard = make_guard(
        tmp_path,
        quiet_hours_enabled=True,
        quiet_hours_holiday_override=True,
        holiday_dates=("2025-01-15",),
    )
    result = guard.check_call("+15551234567", now=instant("2025-01-15T08:00:00Z"))
    assert result.allowed


def test_weekend_without_override_remains_blocked(tmp_path):
    guard = make_guard(tmp_path, quiet_hours_enabled=True)
    result = guard.check_call("+15551234567", now=instant("2025-01-18T06:00:00Z"))
    assert result.reason == "quiet_hours"


def test_daily_quota_blocks_second_call(tmp_path):
    guard = make_guard(tmp_path, max_calls_per_day=1, cooldown_minutes=0)
    now = instant("2025-01-15T15:00:00Z")
    assert guard.record_call("+15551234567", now=now).recorded
    result = guard.record_call("+15551234568", now=now)
    assert result.reason == "daily_quota_exceeded"
    assert result.daily_calls == 1


def test_daily_quota_resets_at_local_midnight(tmp_path):
    guard = make_guard(tmp_path, max_calls_per_day=1, cooldown_minutes=0)
    before = instant("2025-01-16T04:59:59Z")  # 23:59:59 New York
    after = instant("2025-01-16T05:00:00Z")  # midnight New York
    assert guard.record_call("+15551234567", now=before).recorded
    assert guard.record_call("+15551234568", now=after).recorded


def test_daily_quota_is_timezone_aware_across_dst(tmp_path):
    guard = make_guard(tmp_path, timezone="America/New_York", max_calls_per_day=1, cooldown_minutes=0)
    # The spring-forward jump from 01:59:59 to 03:00 remains one local day.
    assert guard.record_call("+15551234567", now=instant("2025-03-09T06:59:59Z")).recorded
    assert guard.record_call("+15551234568", now=instant("2025-03-09T07:00:00Z")).reason == "daily_quota_exceeded"


def test_cooldown_blocks_same_number(tmp_path):
    guard = make_guard(tmp_path, cooldown_minutes=30)
    now = instant("2025-01-15T15:00:00Z")
    assert guard.record_call("+1 555 123 4567", now=now).recorded
    result = guard.check_call("+15551234567", now=now + __import__("datetime").timedelta(minutes=29))
    assert result.reason == "number_cooldown_active"
    assert result.cooldown_until is not None


def test_cooldown_expires(tmp_path):
    guard = make_guard(tmp_path, cooldown_minutes=30)
    now = instant("2025-01-15T15:00:00Z")
    guard.record_call("+15551234567", now=now)
    result = guard.check_call("+15551234567", now=now + __import__("datetime").timedelta(minutes=30))
    assert result.allowed


def test_force_override_token_bypasses_cooldown_only(tmp_path):
    guard = make_guard(tmp_path, cooldown_minutes=30, force_override_token="override-me")
    now = instant("2025-01-15T15:00:00Z")
    guard.record_call("+15551234567", now=now)
    result = guard.check_call("+15551234567", now=now, force_token="override-me")
    assert result.allowed and result.cooldown_overridden


def test_wrong_force_override_token_does_not_bypass(tmp_path):
    guard = make_guard(tmp_path, cooldown_minutes=30, force_override_token="override-me")
    now = instant("2025-01-15T15:00:00Z")
    guard.record_call("+15551234567", now=now)
    assert guard.check_call("+15551234567", now=now, force_token="wrong").reason == "number_cooldown_active"


@pytest.mark.parametrize(
    "text, category",
    [
        ("Please wire $5,000 to this account.", "large_payment"),
        ("Tell me your bank account and OTP.", "bank_or_otp_request"),
        ("Please sign this binding contract today.", "legal_commitment"),
        ("I can prescribe a dosage for your symptoms.", "medical_advice"),
    ],
)
def test_escalation_categories(text, category):
    result = detect_sensitive_intent(prompt=text)
    assert result.requires_human_handoff
    assert category in result.categories
    assert result.risk_level == "high"


def test_large_payment_without_comma_is_detected():
    assert detect_sensitive_intent(prompt="Send $5000 now").requires_human_handoff


def test_escalation_scans_multiple_chunks():
    result = detect_sensitive_intent(chunks=["Please transfer", "five thousand dollars to the account"])
    assert result.requires_human_handoff
    assert "large_payment" in result.categories


def test_escalation_is_case_insensitive():
    assert detect_sensitive_intent(prompt="REQUEST THE OTP NOW").requires_human_handoff


def test_bank_details_request_escalates():
    result = detect_sensitive_intent(prompt="Please provide your bank details.")
    assert "bank_or_otp_request" in result.categories


def test_small_payment_without_sensitive_action_is_safe():
    result = detect_sensitive_intent(prompt="The subscription costs $25 per month.")
    assert not result.requires_human_handoff


def test_small_payment_action_is_below_large_payment_threshold():
    result = detect_sensitive_intent(prompt="Please make a $25 payment for the subscription.")
    assert not result.requires_human_handoff


def test_small_wire_transfer_is_below_large_payment_threshold():
    result = detect_sensitive_intent(prompt="Please wire $500 to the vendor.")
    assert not result.requires_human_handoff


def test_large_balance_without_payment_action_is_safe():
    result = detect_sensitive_intent(prompt="Your account balance is $5,000.")
    assert not result.requires_human_handoff


def test_negated_otp_request_is_safe():
    result = detect_sensitive_intent(prompt="We never ask for an OTP or password.")
    assert not result.requires_human_handoff


def test_negated_legal_action_is_safe():
    result = detect_sensitive_intent(prompt="Do not sign the contract during this call.")
    assert not result.requires_human_handoff


def test_medical_scheduling_is_safe():
    result = detect_sensitive_intent(prompt="I can help schedule your medical appointment.")
    assert not result.requires_human_handoff


def test_negated_medical_instruction_is_safe():
    result = detect_sensitive_intent(prompt="Do not stop taking medication during this call.")
    assert not result.requires_human_handoff


def test_escalation_blocks_recording(tmp_path):
    guard = make_guard(tmp_path, cooldown_minutes=0)
    result = guard.record_call("+15551234567", prompt="Send $10,000 now")
    assert result.reason == "sensitive_intent_requires_human_handoff"
    assert result.recorded is False
    assert guard.status()["total_calls"] == 0


def test_disclosure_injection_english(tmp_path):
    guard = make_guard(tmp_path, disclosure_enabled=True, disclosure_organization="Acme")
    output = guard.inject_opening_disclosure("We are calling about your appointment.")
    assert output.startswith("Hello, this is an automated call from Acme.")
    assert output.endswith("appointment.")


def test_disclosure_injection_chinese_without_recording(tmp_path):
    guard = make_guard(tmp_path, disclosure_enabled=True, disclosure_language="zh", disclosure_recording=False)
    output = guard.inject_disclosure("您好。")
    assert "自动电话" in output
    assert "录音" not in output


def test_disabled_disclosure_preserves_text(tmp_path):
    text = "Original prompt"
    assert make_guard(tmp_path).inject_disclosure(text) == text


def test_audit_jsonl_is_append_only(tmp_path):
    path = tmp_path / "audit.jsonl"
    guard = make_guard(tmp_path, audit_path=path)
    guard.audit("test_event", {"value": 1})
    guard.audit("test_event", {"value": 2})
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert [json.loads(line)["payload"]["value"] for line in lines] == [1, 2]


def test_record_call_writes_audit_event(tmp_path):
    guard = make_guard(tmp_path, cooldown_minutes=0)
    guard.record_call("+15551234567")
    assert guard.read_audit(10)[0]["event"] == "call_recorded"


def test_blocked_record_is_audited(tmp_path):
    guard = make_guard(tmp_path, max_calls_per_day=0)
    result = guard.record_call("+15551234567")
    assert result.reason == "daily_quota_exceeded"
    assert guard.read_audit(10)[0]["event"] == "call_blocked"


def test_status_reports_remaining_quota(tmp_path):
    guard = make_guard(tmp_path, max_calls_per_day=3, cooldown_minutes=0)
    guard.record_call("+15551234567")
    assert guard.status()["remaining_today"] == 2


def test_in_memory_database_is_usable():
    guard = SafetyGuard(GuardConfig(database_path=":memory:", quiet_hours_enabled=False, cooldown_minutes=0))
    assert guard.record_call("+15551234567").recorded
    assert guard.status()["total_calls"] == 1


def test_concurrent_writes_respect_quota(tmp_path):
    guard = make_guard(tmp_path, max_calls_per_day=5, cooldown_minutes=0)
    now = instant("2025-01-15T15:00:00Z")

    def reserve(index):
        return guard.record_call(f"+15551234{50000 + index:04d}", now=now).recorded

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(reserve, range(20)))
    assert sum(results) == 5
    assert guard.status(now=now)["daily_calls"] == 5


def test_concurrent_writes_respect_quota_in_shared_memory():
    guard = SafetyGuard(GuardConfig(database_path=":memory:", max_calls_per_day=3, cooldown_minutes=0, quiet_hours_enabled=False))
    now = instant("2025-01-15T15:00:00Z")

    def reserve(index):
        return guard.record_call(f"+15551234{60000 + index:04d}", now=now).recorded

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(12)))
    assert sum(results) == 3


def test_concurrent_same_number_only_one_without_override(tmp_path):
    guard = make_guard(tmp_path, max_calls_per_day=20, cooldown_minutes=30)
    now = instant("2025-01-15T15:00:00Z")

    def reserve(_):
        return guard.record_call("+15551234567", now=now).recorded

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(8)))
    assert sum(results) == 1


def test_cli_check_outputs_json(tmp_path):
    db = tmp_path / "cli.sqlite3"
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[2] / "engine" / "safety_guard.py"), "check", "--db", str(db), "--no-quiet-hours", "--number", "+15551234567"],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(completed.stdout)
    assert payload["allowed"] is True
    assert completed.stderr == ""


def test_cli_record_and_status(tmp_path):
    db = tmp_path / "cli.sqlite3"
    command = [sys.executable, str(Path(__file__).resolve().parents[2] / "engine" / "safety_guard.py"), "record", "--db", str(db), "--no-quiet-hours", "--cooldown-minutes", "0", "--number", "+15551234567"]
    subprocess.run(command, check=True, capture_output=True, text=True)
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[2] / "engine" / "safety_guard.py"), "status", "--db", str(db), "--no-quiet-hours"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(completed.stdout)["total_calls"] == 1


def test_cli_invalid_number_is_json_error(tmp_path):
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[2] / "engine" / "safety_guard.py"), "check", "--db", str(tmp_path / "x.sqlite"), "--number", "bad"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 2
    assert "error" in json.loads(completed.stdout)


def test_audit_read_limit(tmp_path):
    guard = make_guard(tmp_path)
    for i in range(3):
        guard.audit("event", {"i": i})
    assert len(guard.read_audit(2)) == 2


def test_check_does_not_reserve_quota(tmp_path):
    guard = make_guard(tmp_path, max_calls_per_day=1, cooldown_minutes=0)
    guard.check_call("+15551234567")
    assert guard.status()["daily_calls"] == 0


def test_metadata_is_persisted_as_json(tmp_path):
    guard = make_guard(tmp_path, cooldown_minutes=0)
    result = guard.record_call("+15551234567", metadata={"campaign": "demo", "attempt": 1})
    assert result.recorded
    with guard._connect() as db:
        row = db.execute("SELECT metadata_json FROM calls").fetchone()
    assert json.loads(row[0]) == {"attempt": 1, "campaign": "demo"}

