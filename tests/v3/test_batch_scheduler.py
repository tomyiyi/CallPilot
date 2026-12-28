"""Offline tests using reserved 555-01xx numbers, simulated providers and virtual time."""

import asyncio
import csv
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from batch_scheduler import BatchScheduler, GuardDecision, RetryPolicy, State, main, normalize_phone


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def advance(self, seconds):
        assert seconds > 0
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def db(tmp_path):
    return tmp_path / "calls.sqlite"


def connect(db, clock, **kwargs):
    return BatchScheduler(db, clock=clock, sleep=clock.advance, poll_interval=600, **kwargs)


@pytest.fixture
def scheduler(db, clock):
    with connect(db, clock) as instance:
        yield instance


def contacts(count=1):
    return io.StringIO("phone\n" + "".join(f"20255501{i:02d}\n" for i in range(count)))


def outcomes(*values):
    replies = iter(values)
    return lambda call: next(replies)


def journal(scheduler, kind):
    return [event for event in scheduler.iter_events("demo") if event["kind"] == kind]


@pytest.mark.parametrize("raw,code,expected", [
    (" (202) 555-0100 ", "1", "+12025550100"),
    ("1.202.555.0100", "1", "+12025550100"),
    ("+1 (202) 555 0100", None, "+12025550100"),
    ("00 44 20 7946 0100", "1", "+442079460100"),
    ("20 7946 0100", "44", "+442079460100"),
    ("+49 12345 67890123", None, "+491234567890123"),
])
def test_e164(raw, code, expected):
    assert normalize_phone(raw, code) == expected


@pytest.mark.parametrize("raw", [
    "", "00000", "+02025550100", "5550100", "+1234567890123456", "2025550100 ext 2",
    "++12025550100", "202+5550100", "٢٠٢٥٥٥٠١٠٠", "20255501000", "tel:+12025550100",
    "(2025550100", "202)5550100(", "202)5550100", "-2025550100", "2025550100.",
])
def test_invalid_phone(raw):
    with pytest.raises(ValueError):
        normalize_phone(raw)


def test_international_only_requires_prefix():
    with pytest.raises(ValueError):
        normalize_phone("2025550100", None)


def test_csv_bom_json_strings_and_first_valid_duplicate_wins(scheduler, tmp_path):
    source = tmp_path / "contacts.csv"
    with source.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow([" phone ", "variables", "group"])
        writer.writerow(["2025550100", "[]", "ignored"])
        writer.writerow(["1 (202) 555-0100", '{"count":2,"tags":["x",true]}', "a,b"])
        writer.writerow(["+1 202-555-0100", "{}", "other"])
        writer.writerow(["0012025550100", "", "other"])
        writer.writerow(["2025550101", "", "line\nbreak"])
    stats = scheduler.import_csv("demo", source)
    assert (stats["inserted"], stats["duplicates"], stats["invalid"]) == (2, 2, 1)
    assert stats["errors"][0]["line"] == 2
    calls = []
    scheduler.run("demo", lambda call: calls.append(call) or "COMPLETED")
    assert [call.phone for call in calls] == ["+12025550100", "+12025550101"]
    assert calls[0].variables == {"count": 2, "tags": ["x", True], "group": "a,b"}
    assert calls[1].variables == {"group": "line\nbreak"}


def test_row_errors_skip_only_invalid_rows_and_do_not_leak_input(scheduler):
    source = io.StringIO(
        'phone,variables,group\n\n'
        'bad-input,{},a\n2025550100,{,b\n2025550101,null,c\n'
        '2025550102,"{""group"":1}",d\n2025550103,"{""x"":NaN}",e\n'
        '2025550104,{}\n2025550105,{},x,y\n2025550106,,z\n'
    )
    stats = scheduler.import_csv("demo", source)
    assert stats["inserted"] == 1
    assert stats["invalid"] == 7
    assert [err["line"] for err in stats["errors"]] == list(range(3, 10))
    assert "bad-input" not in str(stats)
    assert "20255501" not in str(stats)


@pytest.mark.parametrize("header", ["", "name", "phone,phone", "phone,", "phone,a, a "])
def test_invalid_header_does_not_create_campaign(scheduler, header):
    with pytest.raises(ValueError, match="headers"):
        scheduler.import_csv("demo", io.StringIO(header))
    with pytest.raises(ValueError, match="unknown"):
        scheduler.summary("demo")


def test_csv_syntax_failure_rolls_back_new_contacts(scheduler):
    scheduler.import_csv("demo", contacts())
    with pytest.raises(csv.Error):
        scheduler.import_csv("demo", io.StringIO('phone\n2025550101\n"unterminated'))
    assert scheduler.summary("demo")["total"] == 1
    assert len(journal(scheduler, "imported")) == 1


def test_reimport_preserves_completed_and_adds_new_contacts(scheduler):
    scheduler.import_csv("demo", contacts())
    scheduler.run("demo", outcomes("COMPLETED"))
    stats = scheduler.import_csv("demo", contacts(2))
    assert stats == {"inserted": 1, "duplicates": 1, "invalid": 0, "errors": []}
    assert scheduler.summary("demo")["status"] == "ACTIVE"
    seen = []
    report = scheduler.run("demo", lambda call: seen.append(call.phone) or "BUSY", limit=1)
    assert seen == ["+12025550101"]
    assert report["attempts"] == 2
    assert report["states"]["COMPLETED"]["contacts"] == 1


def test_reimport_cannot_change_the_policy(scheduler):
    scheduler.import_csv("demo", contacts(), policy=RetryPolicy(max_attempts=1))
    with pytest.raises(ValueError, match="settings"):
        scheduler.import_csv("demo", contacts(2))
    assert scheduler.summary("demo")["total"] == 1


def test_campaigns_have_independent_state_and_rates(scheduler):
    scheduler.import_csv("demo", contacts(2))
    scheduler.import_csv("other", contacts(2))
    scheduler.run("demo", outcomes("BUSY"), wait=False)
    scheduler.pause("demo")
    result = scheduler.run("other", outcomes("COMPLETED"), wait=False)
    assert result["attempts"] == result["terminal"] == 1
    assert result["status"] == "ACTIVE"
    assert scheduler.summary("demo")["status"] == "PAUSED"
    assert all(event["campaign"] == "demo" for event in scheduler.iter_events("demo"))


@pytest.mark.parametrize("bad", [
    {"max_attempts": 0}, {"max_attempts": 2.5}, {"max_attempts": True},
    {"busy_delay": -1}, {"no_answer_delay": float("nan")}, {"failed_delay": -2},
    {"max_delay": float("inf")}, {"leave_message": "yes"},
])
def test_invalid_policy_rejected(bad):
    with pytest.raises(ValueError):
        RetryPolicy(**bad)


@pytest.mark.parametrize("bad", [
    {"rate": 0}, {"rate": 1e-320}, {"rate": float("nan")}, {"country_code": "01"},
])
def test_invalid_import_configuration(scheduler, bad):
    with pytest.raises(ValueError):
        scheduler.import_csv("demo", contacts(), **bad)


@pytest.mark.parametrize("outcome,expected", [
    ("busy", [0, 5, 10, 15, 20]),
    ("NO_ANSWER", [0, 10, 30, 55, 80]),
    (State.FAILED, [0, 8, 16, 24, 32]),
    ("COMPLETED", [0]),
    ("VOICEMAIL", [0]),
])
def test_exact_dispatch_times_and_terminal_states(scheduler, clock, outcome, expected):
    policy = RetryPolicy(max_attempts=5, busy_delay=5, no_answer_delay=10,
                         max_delay=25, failed_delay=8)
    scheduler.import_csv("demo", contacts(), policy=policy)
    observed = []

    def dial(call):
        observed.append((call.attempt, clock() - 1000))
        return outcome

    result = scheduler.run("demo", dial)
    assert observed == list(enumerate(expected, start=1))
    assert result["states"][outcome.upper()] == {
        "contacts": 1, "attempts": len(expected), "scheduled": 0, "terminal": 1,
    }
    assert result["status"] == "FINISHED"
    assert result["next_at"] is None
    assert journal(scheduler, "result")[-1]["next_at"] is None


def test_mixed_outcomes_share_attempt_cap_and_exponent(scheduler):
    scheduler.import_csv("demo", contacts())
    result = scheduler.run("demo", outcomes("BUSY", "NO_ANSWER", "BUSY"))
    assert [e["next_at"] for e in journal(scheduler, "result")] == [1030, 1150, None]
    assert result["attempts"] == 3
    assert result["states"]["BUSY"]["terminal"] == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_voicemail_instructions_passed_to_dialer(scheduler, enabled):
    scheduler.import_csv("demo", contacts(), policy=RetryPolicy(leave_message=enabled))
    instructions = []
    summary = scheduler.run("demo", lambda c: instructions.append(c.leave_message) or "VOICEMAIL")
    assert instructions == [enabled]
    assert summary["states"]["VOICEMAIL"]["terminal"] == 1


def test_failure_retry_and_redacted_exception(scheduler):
    scheduler.import_csv("demo", contacts(), policy=RetryPolicy(failed_delay=3))

    def dial(call):
        if call.attempt == 1:
            raise TimeoutError("sensitive diagnostic")
        return "completed"

    result = scheduler.run("demo", dial)
    assert result["states"]["COMPLETED"]["attempts"] == 2
    first, second = journal(scheduler, "result")
    assert first["outcome"] == "FAILED"
    assert first["error"] == "TimeoutError"
    assert "sensitive diagnostic" not in str(first)
    assert second["at"] - first["at"] == 3


@pytest.mark.parametrize("bad", ["PENDING", "cancelled", "unknown", "DIALING", None, 1])
def test_invalid_result_is_a_terminal_failure_by_default(scheduler, bad):
    scheduler.import_csv("demo", contacts(2))
    summary = scheduler.run("demo", outcomes(bad, "COMPLETED"))
    assert summary["states"]["FAILED"]["terminal"] == 1
    assert summary["states"]["COMPLETED"]["terminal"] == 1
    assert journal(scheduler, "result")[0]["error"]


def test_fair_tie_breaking_and_rate_limit_with_immediate_retries(scheduler, clock):
    scheduler.import_csv("demo", contacts(3), rate=4, policy=RetryPolicy(busy_delay=0))
    seen = []

    def dial(call):
        seen.append((call.contact_id, call.attempt, clock()))
        return "BUSY" if call.attempt == 1 else "COMPLETED"

    scheduler.run("demo", dial)
    assert seen == [(1, 1, 1000), (1, 2, 1000.25), (2, 1, 1000.5),
                    (3, 1, 1000.75), (2, 2, 1001), (3, 2, 1001.25)]


def test_backoff_from_finish_and_rate_from_start(scheduler, clock):
    scheduler.import_csv("demo", contacts(2), rate=0.5)

    def dial(call):
        clock.advance(4)
        return "BUSY" if call.contact_id == 1 and call.attempt == 1 else "COMPLETED"

    scheduler.run("demo", dial)
    assert [e["at"] for e in journal(scheduler, "dialing")] == [1000, 1004, 1034]
    assert clock.sleeps == [4, 4, 26, 4]


def test_checkpoint_survives_close_reopen_preserves_rate_and_policy(db, clock):
    with connect(db, clock) as first:
        first.import_csv("demo", contacts(2), rate=0.25,
                         policy=RetryPolicy(busy_delay=9, max_attempts=2))
        snapshot = first.run("demo", outcomes("BUSY"), limit=1)
        assert snapshot["next_at"] == 1004
    with connect(db, clock) as second:
        assert second.run("demo", outcomes(), wait=False) == snapshot
        final = second.run("demo", outcomes("COMPLETED", "BUSY"))
        assert [e["at"] for e in journal(second, "dialing")] == [1000, 1004, 1009]
        assert final["states"]["BUSY"]["terminal"] == 1
        assert final["states"]["COMPLETED"]["terminal"] == 1
        assert final["attempts"] == 3
        assert second.run("demo", outcomes()) == final


def test_hard_process_exit_replays_only_unconfirmed_attempt(db, clock):
    with connect(db, clock) as first:
        first.import_csv("demo", contacts(2), policy=RetryPolicy(max_attempts=1))
        first.run("demo", outcomes("COMPLETED"), limit=1)
    # Terminate without returning from the callback, closing SQLite or running finally.
    worker = """
import os, sys
from batch_scheduler import BatchScheduler
runner = BatchScheduler(sys.argv[1], clock=lambda: 1001, lease_seconds=5)
def dial(call):
    print(call.idempotency_key, flush=True)
    os._exit(42)
runner.run("demo", dial, wait=False)
"""
    crash = subprocess.run([sys.executable, "-B", "-c", worker, str(db)],
                           cwd=Path(__file__).parent, capture_output=True, text=True, timeout=10)
    assert crash.returncode == 42, crash.stderr
    clock.advance(2)
    with connect(db, clock) as restarted:
        snapshot = restarted.run("demo", outcomes(), wait=False)
        assert snapshot["states"]["DIALING"]["contacts"] == 1
        assert snapshot["next_at"] == 1006
        assert snapshot["terminal"] == 1
        calls = []
        final = restarted.run("demo", lambda call: calls.append(call) or "BUSY")
        assert clock() == 1006
        assert [call.idempotency_key for call in calls] == [crash.stdout.strip()]
        assert calls[0].attempt == 1
        assert final["attempts"] == 2
        assert final["states"]["COMPLETED"]["contacts"] == 1
        assert final["states"]["BUSY"]["terminal"] == 1
        assert len(journal(restarted, "recovered")) == 1


def test_crash_on_retry_preserves_attempt_identity_and_cap(scheduler, clock):
    scheduler.import_csv("demo", contacts(), policy=RetryPolicy(max_attempts=2))
    calls = []

    def interrupted(call):
        calls.append(call)
        if call.attempt == 1:
            return "BUSY"
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scheduler.run("demo", interrupted)
    result = scheduler.run("demo", lambda call: calls.append(call) or "NO_ANSWER")
    assert [call.attempt for call in calls] == [1, 2, 2]
    assert calls[0].idempotency_key != calls[1].idempotency_key
    assert calls[1].idempotency_key == calls[2].idempotency_key
    assert calls[1].dispatch_id != calls[2].dispatch_id
    assert result["terminal"] == 1
    assert result["attempts"] == 2
    assert clock() == 1150


def test_recovery_honors_start_spacing_even_if_lease_is_short(db, clock):
    with connect(db, clock, lease_seconds=1) as runner:
        runner.import_csv("demo", contacts(), rate=0.1)

        def interrupted(call):
            raise SystemExit

        with pytest.raises(SystemExit):
            runner.run("demo", interrupted)
        assert runner.summary("demo")["next_at"] == 1010
        runner.run("demo", outcomes("COMPLETED"))
        assert clock() == 1010


def test_live_lease_blocks_second_runner_even_when_other_contact_is_due(scheduler, db, clock):
    scheduler.import_csv("demo", contacts(2))
    observations = []

    async def first(call):
        clock.advance(2)
        with connect(db, clock) as other:
            observations.append(await other.run_async("demo", outcomes(), wait=False))
        return "COMPLETED"

    result = scheduler.run("demo", first, limit=1)
    assert observations[0]["states"]["DIALING"]["contacts"] == 1
    assert observations[0]["attempts"] == 1
    assert result["terminal"] == 1
    assert result["scheduled"] == 1


def test_late_callback_cannot_override_new_owner(db, clock):
    calls = []
    with connect(db, clock, lease_seconds=3) as old, connect(db, clock) as new:
        old.import_csv("demo", contacts())

        async def slow(call):
            calls.append(call)
            clock.advance(4)
            await new.run_async("demo", lambda replay: calls.append(replay) or "COMPLETED")
            return "BUSY"

        result = old.run("demo", slow)
        assert result["states"]["COMPLETED"]["terminal"] == 1
        assert result["attempts"] == 1
        assert calls[0].idempotency_key == calls[1].idempotency_key
        assert journal(old, "ignored")[0]["dispatch_id"] == calls[0].dispatch_id


def test_async_cancel_leaves_a_recoverable_claim(scheduler):
    scheduler.import_csv("demo", contacts())
    seen = []

    async def scenario():
        started = asyncio.Event()

        async def blocked(call):
            seen.append(call)
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(scheduler.run_async("demo", blocked))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await scheduler.run_async("demo", lambda c: seen.append(c) or "COMPLETED")

    assert asyncio.run(scenario())["attempts"] == 1
    assert seen[0].idempotency_key == seen[1].idempotency_key


def test_pause_in_flight_saves_outcome_and_requires_explicit_resume(db, clock):
    with connect(db, clock) as runner, connect(db, clock) as admin:
        runner.import_csv("demo", contacts(2))

        def dial(call):
            admin.pause("demo")
            admin.pause("demo")
            return "BUSY"

        paused = runner.run("demo", dial)
        assert paused["status"] == "PAUSED"
        assert paused["states"]["BUSY"]["scheduled"] == 1
        assert paused["attempts"] == 1
    with connect(db, clock) as restarted:
        assert restarted.run("demo", outcomes()) == paused
        restarted.resume("demo")
        restarted.resume("demo")
        final = restarted.run("demo", outcomes("COMPLETED", "COMPLETED"))
        assert final["attempts"] == 3
        assert final["states"]["COMPLETED"]["contacts"] == 2
        assert len(journal(restarted, "paused")) == len(journal(restarted, "resumed")) == 1


def test_pause_during_backoff_checks_controls_at_poll_interval(db, clock):
    with connect(db, clock) as admin:
        admin.import_csv("demo", contacts())

        async def sleep(delay):
            clock.advance(delay)
            admin.pause("demo")

        with BatchScheduler(db, clock=clock, sleep=sleep, poll_interval=0.5) as runner:
            result = runner.run("demo", outcomes("NO_ANSWER"))
            assert result["status"] == "PAUSED"
            assert result["next_at"] == 1060
            assert clock.sleeps == [0.5]


def test_cancel_in_flight_fences_result_and_preserves_terminal_contacts(scheduler, db, clock):
    scheduler.import_csv("demo", contacts(5))
    scheduler.run("demo", outcomes("COMPLETED", "FAILED", "BUSY"), limit=3)

    def dial(call):
        with connect(db, clock) as admin:
            admin.cancel("demo")
        return "COMPLETED"

    result = scheduler.run("demo", dial)
    assert result["status"] == "CANCELLED"
    assert result["terminal"] == 5
    assert result["scheduled"] == 0
    assert result["next_at"] is None
    assert result["states"]["COMPLETED"]["contacts"] == 1
    assert result["states"]["FAILED"]["contacts"] == 1
    assert result["states"]["CANCELLED"]["contacts"] == 3
    assert result["states"]["CANCELLED"]["attempts"] == 2
    assert len(journal(scheduler, "ignored")) == 1


def test_cancel_is_idempotent_and_irreversible(scheduler):
    scheduler.import_csv("demo", contacts())
    scheduler.pause("demo")
    scheduler.cancel("demo")
    scheduler.cancel("demo")
    with pytest.raises(ValueError, match="cancelled"):
        scheduler.resume("demo")
    with pytest.raises(ValueError, match="cancelled"):
        scheduler.import_csv("demo", contacts(2))
    assert scheduler.run("demo", outcomes())["attempts"] == 0
    assert len(journal(scheduler, "cancelled")) == 1


def test_sync_and_async_entry_points_produce_identical_journals():
    def scenario(use_async):
        clock = Clock()
        with connect(":memory:", clock) as runner:
            runner.import_csv("demo", contacts(2))
            replies = outcomes("BUSY", "COMPLETED", "NO_ANSWER", "VOICEMAIL")

            async def provider(call):
                await asyncio.sleep(0)
                return replies(call)

            if use_async:
                report = asyncio.run(runner.run_async("demo", provider))
            else:
                report = runner.run("demo", replies)
            return report, list(runner.iter_events("demo"))

    assert scenario(True) == scenario(False)


def test_sync_run_in_event_loop_rejected_before_claim(scheduler):
    scheduler.import_csv("demo", contacts())

    async def scenario():
        with pytest.raises(RuntimeError, match="run_async"):
            scheduler.run("demo", outcomes())

    asyncio.run(scenario())
    assert scheduler.summary("demo")["attempts"] == 0


def test_invalid_run_arguments_leave_queue_untouched(scheduler):
    scheduler.import_csv("demo", contacts())
    with pytest.raises(ValueError, match="limit"):
        scheduler.run("demo", outcomes(), limit=0)
    with pytest.raises(TypeError, match="dialer"):
        scheduler.run("demo", None)
    assert scheduler.summary("demo")["attempts"] == 0


def test_guard_allow_receives_call_and_preserves_reasonless_normalized_decision(scheduler):
    guarded = []
    dialed = []

    def guard(call):
        guarded.append(call)
        return ("ALLOW", "daily quota has capacity")

    scheduler.import_csv("demo", contacts())
    summary = scheduler.run("demo", lambda call: dialed.append(call) or "COMPLETED", guard=guard)
    assert [call.idempotency_key for call in guarded] == ["demo:1:1"]
    assert dialed == guarded
    assert summary["progress_pct"] == 100.0
    assert summary["estimated_remaining_seconds"] == 0.0


def test_guard_defer_requeues_without_consuming_attempt_and_uses_absolute_deadline(scheduler, clock):
    decisions = iter([GuardDecision.defer("quiet hours", until=1100), GuardDecision.allow()])
    dialed = []
    scheduler.import_csv("demo", contacts())
    deferred = scheduler.run(
        "demo", lambda call: dialed.append(call) or "COMPLETED",
        guard=lambda call: next(decisions), wait=False,
    )
    assert dialed == []
    assert deferred["attempts"] == 0
    assert deferred["states"]["PENDING"] == {
        "contacts": 1, "attempts": 0, "scheduled": 1, "terminal": 0,
    }
    event = journal(scheduler, "guard_deferred")[0]
    assert event["reason"] == "quiet hours"
    assert event["next_at"] == 1100
    assert event["progress_pct"] == 0.0
    assert event["estimated_remaining_seconds"] == 100.0
    clock.now = 1100
    finished = scheduler.run("demo", lambda call: dialed.append(call) or "COMPLETED",
                             guard=lambda call: GuardDecision.allow())
    assert [call.attempt for call in dialed] == [1]
    assert finished["attempts"] == 1


def test_guard_defer_without_deadline_uses_poll_interval(scheduler, clock):
    scheduler.import_csv("demo", contacts())
    result = scheduler.run("demo", lambda call: pytest.fail("deferred call dialed"),
                           guard=lambda call: ("defer", "daily quota"), wait=False)
    assert result["next_at"] == clock() + scheduler.poll_interval
    assert result["estimated_remaining_seconds"] == scheduler.poll_interval
    assert journal(scheduler, "guard_deferred")[0]["reason"] == "daily quota"


def test_guard_skip_is_terminal_cancelled_with_reason_and_count(scheduler):
    dialed = []
    scheduler.import_csv("demo", contacts(2))
    result = scheduler.run(
        "demo", lambda call: dialed.append(call) or "COMPLETED", limit=1,
        guard=lambda call: ("skip", "per-number cooldown"),
    )
    assert dialed == []
    assert result["cancelled_count"] == 1
    assert result["progress_pct"] == 50.0
    assert result["estimated_remaining_seconds"] == 0.0
    assert result["states"]["CANCELLED"]["attempts"] == 0
    event = journal(scheduler, "guard_skipped")[0]
    assert event["reason"] == "per-number cooldown"
    assert event["progress_pct"] == 50.0


@pytest.mark.parametrize("decision", [
    "invalid", {"action": "bad", "reason": "unsafe"}, ("allow",), object(),
])
def test_guard_error_fails_closed_as_skip(scheduler, decision):
    scheduler.import_csv("demo", contacts())
    result = scheduler.run("demo", lambda call: pytest.fail("invalid guard dialed"),
                           guard=lambda call: decision)
    event = journal(scheduler, "guard_skipped")[0]
    assert event["reason"].startswith("guard_error:")
    assert result["cancelled_count"] == 1
    assert result["attempts"] == 0


def test_async_guard_and_run_override_constructor_guard(scheduler):
    scheduler.import_csv("demo", contacts())
    called = []

    async def guard(call):
        called.append(call.contact_id)
        return {"action": "allow", "reason": "quota ok"}

    async def scenario():
        return await scheduler.run_async("demo", lambda call: "COMPLETED", guard=guard)

    result = asyncio.run(scenario())
    assert called == [1]
    assert result["progress_pct"] == 100.0


def test_pre_dial_guard_alias_is_available_for_integration(scheduler):
    scheduler.import_csv("demo", contacts())
    result = scheduler.run("demo", lambda call: "COMPLETED",
                           pre_dial_guard=lambda call: GuardDecision.allow())
    assert result["progress_pct"] == 100.0


def test_progress_metrics_are_in_each_live_and_replayed_jsonl_event(scheduler, clock):
    stream = io.StringIO()
    scheduler.events = stream
    scheduler.import_csv("demo", contacts(2), rate=2)
    scheduler.run("demo", lambda call: "COMPLETED", limit=1)
    live = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [event["kind"] for event in live] == ["imported", "dialing", "result"]
    assert all("progress_pct" in event and "estimated_remaining_seconds" in event
               for event in live)
    assert live[0]["progress_pct"] == 0.0
    assert live[0]["estimated_remaining_seconds"] == 0.5
    assert live[1]["estimated_remaining_seconds"] == 0.5
    assert live[-1]["progress_pct"] == 50.0
    assert live[-1]["estimated_remaining_seconds"] == 0.5
    assert list(scheduler.iter_events("demo")) == live
    assert scheduler.summary("demo")["progress_pct"] == 50.0


def test_paused_progress_estimate_is_nullable_and_cancel_reports_count(scheduler):
    scheduler.import_csv("demo", contacts(3))
    scheduler.pause("demo")
    paused = scheduler.summary("demo")
    assert paused["progress_pct"] == 0.0
    assert paused["estimated_remaining_seconds"] is None
    scheduler.cancel("demo")
    cancelled = scheduler.summary("demo")
    assert cancelled["progress_pct"] == 100.0
    assert cancelled["estimated_remaining_seconds"] == 0.0
    assert cancelled["cancelled_count"] == 3
    event = journal(scheduler, "cancelled")[0]
    assert event["cancelled_count"] == 3
    assert event["progress_pct"] == 100.0


def test_cli_cancel_outputs_cancelled_count_and_progress(db):
    script = (Path(__file__).resolve().parents[2] / "engine" / "batch_scheduler.py")

    def cli(*args, stdin=None):
        proc = subprocess.run([sys.executable, "-B", str(script), "--db", str(db), *args],
                              text=True, input=stdin, capture_output=True, timeout=10)
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    cli("import", "demo", "-", stdin="phone\n2025550100\n2025550101\n")
    cancelled = json.loads(cli("cancel", "demo"))
    assert cancelled["status"] == "CANCELLED"
    assert cancelled["cancelled_count"] == 2
    assert cancelled["progress_pct"] == 100.0
    assert cancelled["estimated_remaining_seconds"] == 0.0


def test_swift_jsondecoder_decodes_progress_fields(db, tmp_path):
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        pytest.skip("swiftc is unavailable")
    scheduler = BatchScheduler(db, events=None)
    try:
        scheduler.import_csv("demo", contacts(2))
        event = next(scheduler.iter_events("demo"))
        event_file = tmp_path / "event.json"
        event_file.write_text(json.dumps(event), encoding="utf-8")
    finally:
        scheduler.close()
    source = tmp_path / "decode.swift"
    source.write_text(
        """import Foundation
struct ProgressEvent: Decodable {
    let progress_pct: Double
    let estimated_remaining_seconds: Double?
}
let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
let event = try JSONDecoder().decode(ProgressEvent.self, from: data)
print(String(format: \"%.1f\", event.progress_pct))
print(event.estimated_remaining_seconds.map { String(format: \"%.1f\", $0) } ?? \"nil\")
""", encoding="utf-8")
    binary = tmp_path / "decode-progress"
    subprocess.run([swiftc, "-module-cache-path", str(tmp_path / "swift-module-cache"),
                    str(source), "-o", str(binary)], check=True,
                   capture_output=True, text=True, timeout=30)
    decoded = subprocess.run([str(binary), str(event_file)], check=True,
                             capture_output=True, text=True, timeout=10).stdout.splitlines()
    assert decoded == ["0.0", "1.0"]


def test_jsonl_is_committed_ordered_redacted_and_replayable(db, clock):
    stream = io.StringIO()
    with connect(db, clock, events=stream) as runner:
        runner.import_csv("demo", io.StringIO("phone,group\n2025550100,private-field\n"))
        runner.run("demo", outcomes("BUSY", "COMPLETED"))
    lines = stream.getvalue().splitlines()
    assert "private-field" not in stream.getvalue()
    assert "2025550100" not in stream.getvalue()
    events = [json.loads(line) for line in lines]
    assert [event["kind"] for event in events] == [
        "imported", "dialing", "result", "dialing", "result",
    ]
    assert [event["seq"] for event in events] == list(range(1, 6))
    assert events[2]["outcome"] == "BUSY"
    assert events[2]["next_at"] == events[3]["at"] == 1030
    with connect(db, clock) as reader:
        assert list(reader.iter_events("demo")) == events
        assert list(reader.iter_events("demo", after=events[2]["seq"])) == events[3:]


def test_event_sink_failure_does_not_roll_back_completed_call(scheduler, db, clock):
    class BrokenStream(io.StringIO):
        def write(self, line):
            if '"result"' in line:
                raise OSError("sink unavailable")
            return super().write(line)

    scheduler.import_csv("demo", contacts())
    with connect(db, clock, events=BrokenStream()) as runner:
        with pytest.raises(OSError, match="sink unavailable"):
            runner.run("demo", outcomes("COMPLETED"))
    assert scheduler.run("demo", outcomes())["states"]["COMPLETED"]["terminal"] == 1
    assert journal(scheduler, "result")[0]["outcome"] == "COMPLETED"


def test_slow_event_reader_does_not_block_writers_or_tail_new_events(scheduler, db, clock):
    scheduler.import_csv("demo", contacts())
    scheduler.run("demo", outcomes("BUSY"), limit=1)
    replay = scheduler.iter_events("demo")
    assert next(replay)["kind"] == "imported"
    with connect(db, clock) as admin:
        admin.pause("demo")
    assert [e["kind"] for e in replay] == ["dialing", "result"]
    assert [e["kind"] for e in scheduler.iter_events("demo", after=3)] == ["paused"]


def test_multi_page_replay_is_complete_with_interleaved_campaigns(clock):
    with connect(":memory:", clock) as runner:
        for name in ("demo", "other", "demo"):
            runner.import_csv(name, contacts(80), policy=RetryPolicy(max_attempts=2))
            runner.run(name, lambda call: "BUSY", limit=80)
        events = list(runner.iter_events("demo"))
        assert len(events) == 322
        assert all(e["campaign"] == "demo" for e in events)
        assert [e["seq"] for e in events] == [*range(1, 162), *range(323, 484)]


@pytest.fixture
def mixed(scheduler):
    policy = RetryPolicy(busy_delay=2, no_answer_delay=10, max_attempts=2)
    scheduler.import_csv("demo", contacts(6), policy=policy)
    replies = outcomes("COMPLETED", "VOICEMAIL", "FAILED", "BUSY", "NO_ANSWER", "BUSY", "BUSY")
    scheduler.run("demo", replies, limit=7)
    return scheduler


def test_json_report_distinguishes_terminal_and_retrying_with_same_state(mixed):
    snapshot = json.loads(mixed.report("demo"))
    assert snapshot == mixed.summary("demo")
    assert snapshot["campaign"] == "demo"
    assert snapshot["status"] == "ACTIVE"
    assert snapshot["total"] == 6
    assert snapshot["attempts"] == 7
    assert snapshot["scheduled"] == 2
    assert snapshot["terminal"] == 4
    assert snapshot["next_at"] == 1007
    assert set(snapshot["states"]) == {state.value for state in State}
    assert snapshot["states"]["BUSY"] == {
        "contacts": 2, "attempts": 3, "scheduled": 1, "terminal": 1,
    }
    assert snapshot["states"]["NO_ANSWER"]["terminal"] == 0
    assert snapshot["states"]["VOICEMAIL"]["terminal"] == 1


def test_csv_report_all_states_and_column_totals(mixed):
    rows = list(csv.reader(io.StringIO(mixed.report("demo", "csv"))))
    assert rows[0] == ["state", "contacts", "attempts", "scheduled", "terminal"]
    assert [row[0] for row in rows[1:-1]] == [s.value for s in State]
    assert rows[-1] == ["TOTAL", "6", "7", "2", "4"]
    for i in range(1, 5):
        assert sum(int(row[i]) for row in rows[1:-1]) == int(rows[-1][i])


def test_markdown_report_matches_csv(mixed):
    lines = mixed.report("demo", "markdown").splitlines()
    assert lines.pop(1) == "| --- | ---: | ---: | ---: | ---: |"
    rows = list(csv.reader(io.StringIO(mixed.report("demo", "csv"))))
    assert lines == ["| " + " | ".join(row) + " |" for row in rows]
    assert "| BUSY | 2 | 3 | 1 | 1 |" in lines
    assert lines[-1] == "| TOTAL | 6 | 7 | 2 | 4 |"


def test_header_only_campaign_is_finished_with_zero_totals(scheduler):
    scheduler.import_csv("demo", contacts(0))
    summary = scheduler.run("demo", outcomes())
    assert summary["status"] == "FINISHED"
    assert summary["next_at"] is None
    assert scheduler.report("demo", "csv").endswith("TOTAL,0,0,0,0\n")
    with pytest.raises(ValueError, match="format"):
        scheduler.report("demo", "xml")


def test_cli_subprocess_round_trip(db):
    script = (Path(__file__).resolve().parents[2] / "engine" / "batch_scheduler.py")

    def cli(*args, stdin=None):
        proc = subprocess.run([sys.executable, "-B", str(script), "--db", str(db), *args],
                              text=True, input=stdin, capture_output=True, timeout=10)
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    stats = cli("import", "demo", "-", "--rate", "100", "--max-attempts", "1",
                stdin="phone\n2025550100\n+12025550100\n2025550101\n")
    assert json.loads(stats)["duplicates"] == 1
    assert json.loads(cli("pause", "demo"))["status"] == "PAUSED"
    assert cli("run", "demo", "--simulate", "BUSY") == ""
    assert json.loads(cli("resume", "demo"))["status"] == "ACTIVE"
    output = cli("run", "demo", "--simulate", "busy", "--limit", "1")
    events = [json.loads(line) for line in output.splitlines()]
    assert [e["kind"] for e in events] == ["dialing", "result"]
    assert events[1]["outcome"] == "BUSY"
    replayed = cli("events", "demo", "--after", str(events[0]["seq"]))
    assert json.loads(replayed) == events[1]
    assert json.loads(cli("status", "demo"))["attempts"] == 1
    assert json.loads(cli("cancel", "demo"))["status"] == "CANCELLED"
    assert json.loads(cli("report", "demo"))["states"]["BUSY"]["terminal"] == 1
    assert cli("report", "demo", "--format", "csv").endswith("TOTAL,2,1,0,2\n")
    assert "| CANCELLED | 1 | 0 | 0 | 1 |" in cli("report", "demo", "--format", "markdown")


async def simulated_voicemail(call):
    return "VOICEMAIL" if call.leave_message and call.variables["group"] == "a" else "FAILED"


def test_cli_loads_async_dialer_and_saved_options(db, capsys, monkeypatch):
    args = ["--db", str(db)]
    monkeypatch.setattr(sys, "stdin", io.StringIO("phone,group\n2025550100,a\n"))
    assert main(args + ["import", "demo", "-", "--leave-message"]) == 0
    capsys.readouterr()
    assert main(args + ["run", "demo", "--dialer", f"{__name__}:simulated_voicemail",
                        "--due-only"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[-1])["outcome"] == "VOICEMAIL"


@pytest.mark.parametrize("args", [
    ["status", "missing"], ["run", "demo"], ["run", "demo", "--dialer", "missing"],
    ["run", "demo", "--dialer", "json:missing"], ["run", "demo", "--dialer", ""],
    ["run", "demo", "--lease-seconds", "0", "--simulate", "BUSY"],
])
def test_cli_errors_are_actionable_and_do_not_claim_calls(scheduler, db, args, capsys):
    scheduler.import_csv("demo", contacts())
    with pytest.raises(SystemExit) as exc:
        main(["--db", str(db), *args])
    assert exc.value.code == 2
    assert "error:" in capsys.readouterr().err
    assert scheduler.summary("demo")["attempts"] == 0
