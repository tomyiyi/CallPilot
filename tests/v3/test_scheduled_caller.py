"""Deterministic scheduler tests. All databases and executable stubs are temporary."""

import json
import plistlib
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from scheduled_caller import CronExpression, ScheduleStore


UTC = timezone.utc
DUE = datetime(2027, 1, 1, tzinfo=UTC)
STAMP = "2027-01-01T00:00:00.000000Z"
READY = {"bluetooth": True, "proxy": True, "quota": True}
SCRIPT = (Path(__file__).resolve().parents[2] / "engine" / "scheduled_caller.py")


@pytest.fixture
def db(tmp_path):
    with ScheduleStore(tmp_path / "calls.sqlite") as store:
        yield store


@pytest.mark.parametrize("rule, after, expected", [
    ("* * * * *", "2026-12-31T23:59:59Z", "2027-01-01T00:00:00+00:00"),
    ("*/15 * * * *", "2026-06-30T09:45:00Z", "2026-06-30T10:00:00+00:00"),
    ("1,30,59 * * * *", "2026-01-31T23:59:00Z", "2026-02-01T00:01:00+00:00"),
    ("0 22-2 * * *", "2026-12-31T23:00:00Z", "2027-01-01T00:00:00+00:00"),
    ("0 22-2/2 * * *", "2027-01-01T00:00:00Z", "2027-01-01T02:00:00+00:00"),
    ("0 8-16/3 * * *", "2027-01-01T08:00:00Z", "2027-01-01T11:00:00+00:00"),
    ("0 9 * * 1-5", "2027-01-01T09:00:00Z", "2027-01-04T09:00:00+00:00"),
    ("0 0 * * 7", "2027-01-01T00:00:00Z", "2027-01-03T00:00:00+00:00"),
    ("0 0 * * 0", "2027-01-03T00:00:00Z", "2027-01-10T00:00:00+00:00"),
    ("0 12 * * 5-1", "2027-01-04T12:00:00Z", "2027-01-08T12:00:00+00:00"),
    ("0 12 * * 5-1/2", "2027-01-03T12:00:00Z", "2027-01-08T12:00:00+00:00"),
    ("0 8 */2 * 1", "2027-01-01T08:00:00Z", "2027-01-11T08:00:00+00:00"),
    ("0 0 31 * *", "2027-01-31T00:00:00Z", "2027-03-31T00:00:00+00:00"),
    ("0 0 29 2 *", "2024-02-29T00:00:00Z", "2028-02-29T00:00:00+00:00"),
    ("0 0 29 2 *", "2096-02-29T00:00:00Z", "2104-02-29T00:00:00+00:00"),
    ("0 0 1 11-2 *", "2027-02-02T00:00:00Z", "2027-11-01T00:00:00+00:00"),
    ("0 0 1 * 1", "2027-01-01T01:00:00Z", "2027-01-04T00:00:00+00:00"),
    ("0 0 1 * 1", "2026-12-31T23:59:00Z", "2027-01-01T00:00:00+00:00"),
])
def test_cron_next_and_reverse(rule, after, expected):
    cron = CronExpression(rule, "UTC")
    match = cron.next_after(after)
    assert match.isoformat() == expected
    assert cron.previous_or_at(match) == match
    assert cron.previous_or_at(match + timedelta(seconds=59)) == match


def test_cron_shanghai_uses_local_day_and_preserves_timezone():
    cron = CronExpression("0 0 1 1 *")
    match = cron.next_after("2026-12-31T15:59:59Z")
    assert match.isoformat() == "2027-01-01T00:00:00+08:00"
    assert match.tzinfo.key == "Asia/Shanghai"
    assert cron.next_after(match).year == 2028
    assert cron.previous_or_at("2026-12-31T16:01:00Z") == match


def test_cron_skips_nonexistent_local_minute():
    cron = CronExpression("30 2 * * *", "America/New_York")
    assert cron.next_after("2026-03-08T05:00:00Z").isoformat() == "2026-03-09T02:30:00-04:00"


def test_cron_does_not_repeat_fall_back_minute():
    cron = CronExpression("30 1 * * *", "America/New_York")
    assert cron.next_after("2026-11-01T05:30:00Z").day == 2
    assert cron.previous_or_at("2026-11-01T06:10:00Z").isoformat() == "2026-11-01T01:30:00-04:00"


@pytest.mark.parametrize("zone, rule, before, expected", [
    ("America/New_York", "* * * * *", "2027-03-14T06:59:59Z", "2027-03-14T03:00:00-04:00"),
    ("America/New_York", "* * * * *", "2026-11-01T05:59:00Z", "2026-11-01T02:00:00-05:00"),
    ("America/New_York", "0 0 1 1 *", "2027-01-01T04:59:59Z", "2027-01-01T00:00:00-05:00"),
    ("Asia/Shanghai", "0 0 1 1 *", "2026-12-31T15:59:59Z", "2027-01-01T00:00:00+08:00"),
    ("UTC", "0 0 * * 5", "2026-12-31T23:59:59Z", "2027-01-01T00:00:00+00:00"),
])
def test_local_rollovers_in_both_directions(zone, rule, before, expected):
    cron = CronExpression(rule, zone)
    match = cron.next_after(before)
    assert match.isoformat() == expected
    assert cron.previous_or_at(match.astimezone(UTC)).isoformat() == expected
    assert cron.previous_or_at(match.astimezone(UTC) - timedelta(seconds=1)) < match


def test_preflight_spans_spring_gap_and_updates_display_offset(db):
    row = db.create("demo", cron="0 3 * * *", timezone="America/New_York",
                    now="2027-03-13T07:59:59Z")
    assert row["next_run_local"] == "2027-03-13T03:00:00-05:00"
    db.tick("2027-03-13T08:00:00Z")
    assert db.list()[0]["next_run_local"] == "2027-03-14T03:00:00-04:00"
    check, = db.tick("2027-03-14T01:55:00-05:00", check=lambda _: READY)["preflights"]
    call, = db.tick("2027-03-14T03:00:00-04:00")["calls"]
    assert check["slot_id"] == call["slot_id"]


def test_fall_back_second_fold_never_redials(db):
    db.create("demo", cron="30 1 * * *", timezone="America/New_York",
              now="2026-11-01T05:00:00Z", grace_seconds=7200)
    assert db.tick("2026-11-01T01:30:00-04:00")["calls"]
    assert not any(db.tick("2026-11-01T01:30:00-05:00", check=lambda _: READY).values())
    assert db.list()[0]["next_run_local"] == "2026-11-02T01:30:00-05:00"


def test_schedule_display_fields_follow_state_and_timezone(db):
    item = db.create("demo", at="2026-12-31T16:00:00.125Z")
    assert item["next_run_local"] == "2027-01-01T00:00:00.125000+08:00"
    assert item["status_zh"] == "已启用"
    paused = db.pause(item["id"])
    assert paused["status_zh"] == "已暂停"
    assert paused["next_run_local"] == item["next_run_local"]
    assert db.pause(item["id"]) == db.list()[0] == paused
    assert db.resume(item["id"]) == item
    cancelled = db.cancel(item["id"])
    assert cancelled["status_zh"] == "已取消"
    assert cancelled["next_run_local"] is None
    assert db.cancel(item["id"]) == db.list()[0] == cancelled


def test_completed_display_fields_are_stable_after_reopen(tmp_path):
    path = tmp_path / "display.sqlite"
    with ScheduleStore(path) as db:
        row = db.create("demo", at=DUE, timezone="UTC")
        assert row["next_run_local"] == "2027-01-01T00:00:00+00:00"
        db.tick(DUE)
    with ScheduleStore(path) as db:
        completed, = db.list()
        assert completed["next_run_local"] is completed["next_run"] is None
        assert completed["status_zh"] == "已完成"


@pytest.mark.parametrize("rule", [
    "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *",
    "* * * 13 *", "* * * * 8", "*/0 * * * *", "1,,2 * * * *", "-1 * * * *",
    "1-60 * * * *", "*-5 * * * *", "* * * * mon", "@hourly",
])
def test_invalid_cron(rule):
    with pytest.raises(ValueError):
        CronExpression(rule, "UTC")


def test_impossible_cron_is_rejected_without_insert(db):
    with pytest.raises(ValueError, match="no matching date"):
        db.create("demo", cron="0 12 31 2 *", now=DUE)
    assert db.list() == []


@pytest.mark.parametrize("at, zone", [
    ("2027-01-01T08:00:00", "Asia/Shanghai"),
    ("2027-01-01 00:00", "UTC"),
    ("2027-01-01T00:00:00Z", "Asia/Shanghai"),
    ("2027-01-01T08:00:00+08:00", "UTC"),
    ("2027-01-01T08:00:00+0800", "UTC"),
    ("2026-12-31T21:00:00-03:00", "UTC"),
    (DUE, "UTC"),
])
def test_one_shot_normalizes_to_utc(db, at, zone):
    row = db.create("demo", at=at, timezone=zone)
    assert row["at"] == row["next_run"] == STAMP
    assert row["timezone"] == zone
    assert db.list() == [row]


@pytest.mark.parametrize("suffix, micros", [(".1", 100000), (".01", 10000), (".00001", 10)])
def test_subsecond_scheduling(db, suffix, micros):
    row = db.create("demo", at="2027-01-01T00:00:00" + suffix + "Z")
    instant = DUE + timedelta(microseconds=micros)
    assert db.due(instant - timedelta(microseconds=1)) == []
    assert db.tick(instant)["calls"][0]["scheduled_for"] == row["at"]


@pytest.mark.parametrize("kwargs", [
    {}, {"at": DUE, "cron": "* * * * *"}, {"at": "2027-01-01"},
    {"at": "2027-02-29T00:00:00Z"}, {"at": DUE, "timezone": "Invalid/Zone"},
    {"at": DUE, "policy": "always"}, {"at": DUE, "grace_seconds": -1},
    {"at": DUE, "grace_seconds": True}, {"at": DUE, "grace_seconds": 1.5},
    {"at": "2026-03-08T02:30:00", "timezone": "America/New_York"},
    {"at": "2027-01-01T00:00:00+08:99"}, {"cron": 1},
    {"cron": "* * * * *", "now": "2027-01-01T00:00:00"},
])
def test_invalid_schedule(db, kwargs):
    with pytest.raises(ValueError):
        db.create("demo", **kwargs)
    assert db.list() == []


def test_blank_target(db):
    with pytest.raises(ValueError):
        db.create("  ", at=DUE)


def test_timezone_is_persisted_for_recurring_next_run(db):
    row = db.create("demo", cron="0 8 * * *", now=DUE - timedelta(seconds=1))
    assert row["next_run"] == STAMP
    assert db.tick(DUE)["calls"][0]["scheduled_for"] == STAMP
    assert db.list()[0]["next_run"] == "2027-01-02T00:00:00.000000Z"


def test_due_preview_never_mutates_or_consumes(db):
    schedule = db.create("demo", at=DUE)
    assert db.due(DUE - timedelta(microseconds=1)) == []
    preview = db.due(DUE)
    assert preview == db.due(DUE)
    assert preview[0]["action"] == "dial"
    assert db.list() == [schedule]
    assert db.tick(DUE)["calls"] == [dict(preview[0], status="requested")]
    assert db.due(DUE) == []
    assert db.list()[0]["state"] == "completed"
    assert db.list()[0]["next_run"] is None


@pytest.mark.parametrize("policy, grace, delay, action", [
    ("skip_stale", 600, 0, "dial"),
    ("skip_stale", 600, 0.000001, "skip"),
    ("skip_stale", 600, 60, "skip"),
    ("fire_within_grace_window", 0, 0, "dial"),
    ("fire_within_grace_window", 0, 1, "skip"),
    ("fire_within_grace_window", 300, 45, "dial"),
    ("fire_within_grace_window", 300, 300, "dial"),
    ("fire_within_grace_window", 300, 300.000001, "skip"),
    ("fire_within_grace_window", 300, 86400, "skip"),
])
def test_wake_one_shot_policy(db, policy, grace, delay, action):
    db.create("demo", at=DUE, policy=policy, grace_seconds=grace)
    wake = DUE + timedelta(seconds=delay)
    assert db.due(wake)[0]["action"] == action
    dialed = []
    result = db.tick(wake, dial=dialed.append)
    assert len(dialed) == len(result["calls"]) == int(action == "dial")
    assert len(result["skipped"]) == int(action == "skip")
    assert db.list()[0]["state"] == "completed"
    assert not any(db.tick(wake).values())


@pytest.mark.parametrize("delay, expected", [(0, "dial"), (60, "dial"), (61, "skip")])
def test_sleep_coalesces_only_to_latest_recurring_slot(db, delay, expected):
    row = db.create("demo", cron="0 * * * *", timezone="UTC", now=DUE - timedelta(seconds=1),
                    grace_seconds=60)
    wake = datetime(2032, 2, 29, 10, tzinfo=UTC) + timedelta(seconds=delay)
    decision, = db.due(wake)
    assert decision["action"] == expected
    assert decision["coalesced_from"] == row["next_run"]
    assert decision["scheduled_for"] == "2032-02-29T10:00:00.000000Z"
    result = db.tick(wake)
    assert len(result["calls"]) == int(expected == "dial")
    assert len(result["skipped"]) == int(expected == "skip")
    assert db.list()[0]["next_run"] == "2032-02-29T11:00:00.000000Z"
    assert db.due(wake) == []


def test_recurring_skip_does_not_disable_next_call(db):
    db.create("demo", cron="*/10 * * * *", now=DUE - timedelta(seconds=1), policy="skip_stale")
    assert db.tick(DUE + timedelta(minutes=9))["skipped"]
    assert db.tick(DUE + timedelta(minutes=10))["calls"]
    assert db.list()[0]["state"] == "active"


def test_pause_resume_is_idempotent_and_catches_up(db):
    key = db.create("demo", at=DUE)["id"]
    assert db.pause(key) == db.pause(key)
    assert not any(db.tick(DUE - timedelta(minutes=4), check=lambda _: READY).values())
    assert db.due(DUE) == []
    assert not any(db.tick(DUE).values())
    assert db.resume(key) == db.resume(key)
    assert db.tick(DUE + timedelta(seconds=1))["calls"]
    with pytest.raises(ValueError, match="terminal"):
        db.resume(key)


def test_cancel_is_terminal(db):
    key = db.create("demo", at=DUE)["id"]
    db.pause(key)
    assert db.cancel(key) == db.cancel(key)
    assert db.list()[0]["state"] == "cancelled"
    assert db.list()[0]["next_run"] is None
    assert db.due(DUE) == []
    with pytest.raises(ValueError, match="terminal"):
        db.resume(key)


@pytest.mark.parametrize("method", ["pause", "resume", "cancel"])
def test_unknown_id(db, method):
    with pytest.raises(ValueError, match="not found"):
        getattr(db, method)("missing")


@pytest.mark.parametrize("lead, checks, calls", [
    (301, 0, 0), (300, 1, 0), (299, 1, 0), (1, 1, 0), (0, 0, 1), (-1, 0, 1),
])
def test_preflight_window_on_first_poll(db, lead, checks, calls):
    db.create("demo", at=DUE)
    seen = []

    def check(slot):
        seen.append(slot)
        return READY

    result = db.tick(DUE - timedelta(seconds=lead), check=check)
    assert len(result["preflights"]) == len(seen) == checks
    assert len(result["calls"]) == calls
    assert result["notifications"] == result["errors"] == []
    if checks:
        assert result["preflights"] == [dict(seen[0], ready=True, failed_checks=[])]


@pytest.mark.parametrize("failed", [
    ["bluetooth"], ["proxy"], ["quota"], ["bluetooth", "proxy", "quota"],
])
def test_alert_is_structured_and_advisory_and_never_repeats(db, failed):
    schedule = db.create("private-target", at=DUE)
    events = []
    checks = {k: k not in failed for k in READY}
    result = db.tick(DUE - timedelta(minutes=5), check=lambda _: checks, notify=events.append)
    assert result["preflights"][0]["ready"] is False
    assert result["errors"] == []
    assert events == result["notifications"]
    alert, = events
    assert "private-target" not in json.dumps(alert)
    assert alert["categoryIdentifier"] == "CALL_PREFLIGHT"
    assert "08:00" in alert["body"]
    assert alert["title"]
    assert alert["identifier"] == "preflight:" + result["preflights"][0]["slot_id"]
    assert alert["userInfo"] == {
        "schedule_id": schedule["id"], "scheduled_for": STAMP,
        "slot_id": result["preflights"][0]["slot_id"], "failed_checks": failed,
    }
    db.pause(schedule["id"])
    db.resume(schedule["id"])
    assert not any(db.tick(DUE - timedelta(seconds=1), check=lambda _: checks).values())
    assert db.tick(DUE)["calls"][0]["slot_id"] == alert["userInfo"]["slot_id"]


def test_no_check_hook_leaves_preflight_available(db):
    db.create("demo", at=DUE)
    assert not any(db.tick(DUE - timedelta(minutes=5)).values())
    assert db.tick(DUE - timedelta(minutes=3), check=lambda _: READY)["preflights"]


@pytest.mark.parametrize("invalid", [None, True, {}, dict(READY, quota="no"), dict(READY, proxy=1)])
def test_invalid_check_result_alerts(db, invalid):
    db.create("demo", at=DUE)
    result = db.tick(DUE - timedelta(seconds=5), check=lambda _: invalid)
    assert result["errors"][0]["phase"] == "check"
    assert result["notifications"][0]["userInfo"]["failed_checks"] == ["check_error"]


def test_callback_errors_are_isolated_and_redacted(db):
    for name in ("a", "b"):
        db.create(name, at=DUE)

    def fail(_):
        raise RuntimeError("sensitive callback diagnostic")

    result = db.tick(DUE - timedelta(seconds=30), check=fail, notify=fail)
    assert [e["phase"] for e in result["errors"]] == ["check", "notify"] * 2
    assert len(result["notifications"]) == 2
    assert "sensitive" not in json.dumps(result)
    assert not any(db.tick(DUE - timedelta(seconds=1), check=fail).values())


def test_preflight_overlapping_cron_windows_across_midnight(db):
    db.create("demo", cron="* * * * *", now=DUE - timedelta(minutes=3))
    check = lambda _: READY
    initial = db.tick(DUE - timedelta(minutes=3), check=check)
    assert len(initial["preflights"]) == 5
    initial_ids = {event["slot_id"] for event in initial["preflights"]}
    assert len(initial_ids) == 5
    assert not any(db.tick(DUE - timedelta(minutes=3), check=check).values())
    result = db.tick(DUE - timedelta(minutes=2), check=check)
    assert result["calls"][0]["slot_id"] in initial_ids
    new, = result["preflights"]
    assert new["slot_id"] not in initial_ids
    assert new["scheduled_for"] == "2027-01-01T00:03:00.000000Z"


def test_wake_skips_stale_slot_and_checks_upcoming_in_same_tick(db):
    db.create("demo", cron="*/10 * * * *", now=DUE - timedelta(minutes=1), grace_seconds=10)
    result = db.tick(DUE + timedelta(minutes=5), check=lambda _: READY)
    assert result["skipped"][0]["scheduled_for"] == STAMP
    assert result["preflights"][0]["scheduled_for"] == "2027-01-01T00:10:00.000000Z"


def test_persist_claims_across_restarts_and_clock_rollback(tmp_path):
    path = tmp_path / "restart.sqlite"
    before = DUE - timedelta(seconds=1)
    with ScheduleStore(path) as store:
        store.create("demo", cron="0 0 * * *", timezone="UTC", now=before)
        assert store.tick(before, check=lambda _: READY)["preflights"]
    with ScheduleStore(path) as store:
        assert not any(store.tick(before, check=lambda _: READY).values())
        first, = store.tick(DUE)["calls"]
    with ScheduleStore(path) as store:
        for clock in (before, DUE, DUE + timedelta(seconds=1)):
            assert not any(store.tick(clock, check=lambda _: READY).values())
        second, = store.tick(DUE + timedelta(days=1))["calls"]
        assert second["slot_id"] != first["slot_id"]


def test_independent_schedule_ids_do_not_suppress_each_other(db):
    ids = {db.create("demo", at=DUE)["id"] for _ in range(2)}
    calls = []
    result = db.tick(DUE, dial=calls.append)
    assert {c["schedule_id"] for c in calls} == ids
    assert len(result["calls"]) == 2
    assert all(c["status"] == "dispatched" for c in result["calls"])
    assert not any(db.tick(DUE, dial=calls.append).values())
    assert len(calls) == 2


def test_failed_dispatch_is_never_retried(db):
    db.create("demo", at=DUE)
    sent = []

    def disconnected(slot):
        sent.append(slot)
        raise ConnectionError("outcome unknown")

    result = db.tick(DUE, dial=disconnected)
    assert result["calls"][0]["status"] == "failed"
    assert result["errors"] == [{"slot_id": sent[0]["slot_id"], "phase": "dial"}]
    assert not any(db.tick(DUE, dial=disconnected).values())
    assert len(sent) == 1


def test_claim_commits_before_callback_and_survives_abrupt_exit(tmp_path):
    path = tmp_path / "exit.sqlite"

    def crash(_):
        with ScheduleStore(path) as other:
            assert not any(other.tick(DUE).values())
        raise SystemExit(1)

    with ScheduleStore(path) as db:
        db.create("demo", at=DUE)
        with pytest.raises(SystemExit):
            db.tick(DUE, dial=crash)
    with ScheduleStore(path) as db:
        assert db.due(DUE) == []


def test_callback_can_cancel_another_pending_slot(db):
    db.create("first", at=DUE - timedelta(seconds=1))
    other = db.create("second", at=DUE)
    result = db.tick(DUE, dial=lambda _: db.cancel(other["id"]))
    assert [call["target"] for call in result["calls"]] == ["first"]
    assert result["errors"] == []


@pytest.mark.parametrize("phase", ["preflight", "execution"])
def test_racing_pollers_claim_once(tmp_path, phase):
    path = tmp_path / "race.sqlite"
    with ScheduleStore(path) as db:
        db.create("demo", at=DUE)
    clock = DUE if phase == "execution" else DUE - timedelta(minutes=5)
    barrier = Barrier(6)
    seen = []

    def record(slot):
        seen.append(slot["slot_id"])
        return READY

    def poll(_):
        with ScheduleStore(path) as store:
            barrier.wait(timeout=10)
            return store.tick(clock, dial=record, check=record)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(poll, range(6)))
    assert len(seen) == 1
    assert sum(len(r["calls"]) + len(r["preflights"]) for r in results) == 1
    assert not any(r["errors"] for r in results)


@pytest.fixture
def cli(tmp_path):
    def run(*args, code=0, raw=False):
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--db", str(tmp_path / "cli.sqlite"), *args],
            capture_output=True, timeout=15,
        )
        assert proc.returncode == code, (proc.stdout, proc.stderr)
        assert proc.stderr == b""
        if raw:
            return proc.stdout
        assert len(proc.stdout.splitlines()) == 1
        payload = json.loads(proc.stdout)
        assert payload["ok"] is (code == 0)
        return payload

    return run


def test_cli_lifecycle_and_json_dispatch(cli):
    created = cli("create", "--target", "演示", "--at", "2027-01-01T08:00")["schedule"]
    key = created["id"]
    assert cli("list")["schedules"] == [created]
    assert cli("pause", key)["schedule"]["state"] == "paused"
    assert cli("due", "--now", STAMP)["due"] == []
    assert cli("resume", key)["schedule"]["state"] == "active"
    preview, = cli("due", "--now", STAMP)["due"]
    assert cli("tick", "--now", STAMP)["calls"] == [dict(preview, status="requested")]
    assert cli("tick", "--now", STAMP)["calls"] == []


def test_cli_recurring_cancel(cli):
    row = cli("create", "--target", "demo", "--cron", "*/10 * * * *", "--timezone", "UTC",
              "--policy", "skip_stale", "--grace-seconds", "0", "--now", STAMP)["schedule"]
    assert row["next_run"] == "2027-01-01T00:10:00.000000Z"
    assert cli("cancel", row["id"])["schedule"]["state"] == "cancelled"
    assert cli("tick", "--now", row["next_run"])["calls"] == []


@pytest.mark.parametrize("args", [
    ["create", "--target", "demo"], ["create", "--at", STAMP, "--cron", "0 * * * *"],
    ["create", "--target", "demo", "--at", "invalid"], ["tick", "--now", "invalid"],
    ["resume", "absent"], ["tick", "--dial-command", "relative"], ["bad-command"],
])
def test_cli_errors_are_json(cli, args):
    assert cli(*args, code=2)["error"]


def test_cli_check_notify_and_dial_executables(cli, tmp_path):
    def helper(name, output):
        path = tmp_path / (name + " helper")
        path.write_text(
            '#!/bin/sh\ncat > "$0.input"\n' + "echo '" + json.dumps(output) + "'\n",
            encoding="utf-8",
        )
        path.chmod(0o700)
        return str(path)

    check = helper("check", dict(READY, proxy=False))
    notify = helper("notify", {})
    dial = helper("dial", {})
    target = "demo with spaces & punctuation"
    cli("create", "--target", target, "--at", STAMP)
    poll = cli("tick", "--now", "2026-12-31T23:55:00Z", "--check-command", check,
               "--notify-command", notify)
    assert json.loads(Path(check + ".input").read_text())["target"] == target
    assert json.loads(Path(notify + ".input").read_text()) == poll["notifications"][0]
    slot = json.loads(Path(check + ".input").read_text())["slot_id"]
    call, = cli("tick", "--now", STAMP, "--dial-command", dial)["calls"]
    assert call["status"] == "dispatched"
    assert json.loads(Path(dial + ".input").read_text())["slot_id"] == slot


def test_cli_dial_failure_exit_code_and_no_retry(cli, tmp_path):
    bad = tmp_path / "bad"
    bad.write_text("#!/bin/sh\necho 'private diagnostic' >&2\nexit 1\n")
    bad.chmod(0o700)
    cli("create", "--target", "demo", "--at", STAMP)
    result = cli("tick", "--now", STAMP, "--dial-command", str(bad), code=1)
    assert "private diagnostic" not in json.dumps(result)
    assert result["errors"][0]["phase"] == "dial"
    assert cli("tick", "--now", STAMP)["calls"] == []


def test_launchd_defaults_use_user_logs_and_leave_database_untouched(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    xml = cli("launchd-plist", raw=True)
    assert xml.startswith(b"<?xml")
    agent = plistlib.loads(xml, fmt=plistlib.FMT_XML)
    assert agent["Label"] == "com.callpilot.scheduled-caller"
    assert agent["RunAtLoad"] is True
    assert agent["StartInterval"] == 60
    assert agent["Umask"] == 0o077
    assert "UserName" not in agent and "EnvironmentVariables" not in agent
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert Path(agent[key]).parent == tmp_path / "Library" / "Logs"
    assert agent["StandardOutPath"] != agent["StandardErrorPath"]
    assert not (tmp_path / "cli.sqlite").exists()


def test_launchd_plist_escapes_paths_and_runs_generated_arguments(tmp_path):
    folder = tmp_path / "呼叫 & <demo>"
    folder.mkdir()
    dial = folder / "dial helper"
    dial.write_text('#!/bin/sh\ncat > "$0.input"\n')
    dial.chmod(0o700)
    db_path = folder / "calls.sqlite"
    out, err = folder / "output.log", folder / "error.log"
    xml = subprocess.check_output([
        sys.executable, "-B", str(SCRIPT), "--db", str(db_path), "launchd-plist",
        "--label", "org.example.Calls", "--stdout-path", str(out), "--stderr-path", str(err),
        "--check-command", str(dial), "--dial-command", str(dial), "--notify-command", str(dial),
    ])
    agent = plistlib.loads(xml, fmt=plistlib.FMT_XML)
    assert agent["Label"] == "org.example.Calls"
    assert agent["StandardOutPath"] == str(out)
    assert agent["StandardErrorPath"] == str(err)
    assert agent["ProgramArguments"] == [
        sys.executable, str(SCRIPT.absolute()), "--db", str(db_path), "tick",
        "--check-command", str(dial), "--dial-command", str(dial), "--notify-command", str(dial),
    ]
    assert list(folder.iterdir()) == [dial]
    if sys.platform == "darwin":
        subprocess.run(["plutil", "-lint", "-"], input=xml, check=True, capture_output=True)
    with ScheduleStore(db_path) as db:
        db.create("demo", at=datetime.now(UTC) - timedelta(seconds=1))
    result = json.loads(subprocess.check_output(agent["ProgramArguments"], cwd=folder, timeout=15))
    assert result["ok"] and result["calls"][0]["status"] == "dispatched"
    assert json.loads(Path(str(dial) + ".input").read_bytes())["target"] == "demo"


@pytest.mark.parametrize("options", [
    ("--label", "../agent"), ("--label", ""), ("--stdout-path", ""),
    ("--stderr-path", "invalid\x01name"),
])
def test_launchd_invalid_options_return_json(cli, options):
    assert cli("launchd-plist", *options, code=2)["error"]


def test_launchd_rejects_database_as_output(cli, tmp_path):
    assert cli("launchd-plist", "--stdout-path", str(tmp_path / "cli.sqlite"), code=2)["error"]


@pytest.mark.skipif(shutil.which("swift") is None, reason="Swift toolchain unavailable")
def test_swift_jsondecoder_reads_real_cli_responses(cli, tmp_path):
    cli("create", "--target", "演示", "--at", STAMP)
    cli("create", "--target", "expired", "--at", "2026-12-31T23:00:00Z")
    cli("create", "--target", "upcoming", "--cron", "5 8 * * *", "--now", STAMP)
    helper = tmp_path / "check"
    helper.write_text("#!/bin/sh\necho '" + json.dumps(dict(READY, quota=False)) + "'\n")
    helper.chmod(0o700)
    # Pass the original UTF-8 bytes to Foundation without Python JSON re-encoding.
    responses = [
        cli("list", raw=True),
        cli("due", "--now", STAMP, raw=True),
        cli("tick", "--now", STAMP, "--check-command", str(helper), raw=True),
        cli("list", raw=True),
        cli("tick", "--now", STAMP, raw=True),
    ]
    swift = """
    import Foundation

    struct Schedule: Decodable {
        let id, target, timezone, state, statusZh, policy: String
        let graceSeconds: Int
        let at, nextRun, nextRunLocal: Date?
        let cron: String?
    }
    struct Slot: Decodable {
        let scheduleId, slotId, target, timezone: String
        let scheduledFor: Date
        let action, status: String?
        let lateSeconds: Double?
        let ready: Bool?
        let failedChecks: [String]?
    }
    struct Alert: Decodable {
        struct Info: Decodable {
            let scheduleId, slotId: String
            let scheduledFor: Date
            let failedChecks: [String]
        }
        let identifier, categoryIdentifier, title, body: String
        let userInfo: Info
    }
    struct Failure: Decodable { let slotId, phase: String }
    struct Listing: Decodable { let ok: Bool; let schedules: [Schedule] }
    struct Preview: Decodable { let ok: Bool; let due: [Slot] }
    struct Tick: Decodable {
        let ok: Bool
        let calls, skipped, preflights: [Slot]
        let notifications: [Alert]
        let errors: [Failure]
    }

    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    decoder.dateDecodingStrategy = .custom { input in
        let container = try input.singleValueContainer()
        let value = try container.decode(String.self)
        let format = ISO8601DateFormatter()
        if value.contains(".") { format.formatOptions.insert(.withFractionalSeconds) }
        guard let date = format.date(from: value) else {
            throw DecodingError.dataCorruptedError(in: container, debugDescription: "Invalid date")
        }
        return date
    }
    func read<T: Decodable>(_ type: T.Type) throws -> T {
        try decoder.decode(type, from: Data(readLine()!.utf8))
    }
    let before = try read(Listing.self)
    let preview = try read(Preview.self)
    let tick = try read(Tick.self)
    let after = try read(Listing.self)
    let empty = try read(Tick.self)
    precondition(before.ok && preview.ok && tick.ok && after.ok && empty.ok)
    let first = before.schedules[0]
    precondition(first.target == "演示" && first.statusZh == "已启用")
    precondition(first.nextRun != nil && first.nextRun == first.nextRunLocal)
    precondition(before.schedules[2].cron == "5 8 * * *" && before.schedules[2].at == nil)
    precondition(preview.due.map { $0.action } == ["skip", "dial"])
    precondition(tick.calls[0].scheduleId == first.id && tick.calls[0].status == "requested")
    precondition(tick.skipped[0].lateSeconds == 3600 && tick.calls[0].lateSeconds == 0)
    precondition(tick.preflights[0].ready == false && tick.errors.isEmpty)
    precondition(tick.notifications[0].userInfo.failedChecks == ["quota"])
    precondition(tick.notifications[0].userInfo.slotId == tick.preflights[0].slotId)
    precondition(after.schedules[0].nextRunLocal == nil && after.schedules[0].statusZh == "已完成")
    precondition(empty.calls.isEmpty && empty.preflights.isEmpty && empty.skipped.isEmpty)
    print("decoded")
    """
    result = subprocess.run(
        ["swift", "-module-cache-path", str(tmp_path / "swift-cache"), "-e", swift],
        input=b"".join(responses), capture_output=True, timeout=120, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")[-3000:]
    assert result.stdout.strip() == b"decoded"
