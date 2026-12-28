"""Persistent, single-flight outbound call scheduling. See README_batch_scheduler.md."""

from __future__ import annotations

import argparse
import asyncio
import csv
import importlib
import inspect
import io
import json
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Iterator, Mapping, TextIO


class State(str, Enum):
    PENDING = "PENDING"
    DIALING = "DIALING"
    COMPLETED = "COMPLETED"
    BUSY = "BUSY"
    NO_ANSWER = "NO_ANSWER"
    VOICEMAIL = "VOICEMAIL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


OUTCOMES = (State.COMPLETED, State.BUSY, State.NO_ANSWER, State.VOICEMAIL, State.FAILED)


@dataclass(frozen=True)
class GuardDecision:
    """A pre-dial decision returned by a campaign safety guard.

    ``defer_until`` is an absolute Unix timestamp. A defer decision without a
    timestamp is retried after the scheduler poll interval.
    """

    action: str
    reason: str = ""
    defer_until: float | None = None

    def __post_init__(self) -> None:
        action = self.action.lower() if isinstance(self.action, str) else ""
        if action not in {"allow", "defer", "skip"}:
            raise ValueError("guard action must be allow, defer, or skip")
        if not isinstance(self.reason, str):
            raise ValueError("guard reason must be a string")
        if self.defer_until is not None:
            _seconds(self.defer_until, "guard defer_until")
        if action != "defer" and self.defer_until is not None:
            raise ValueError("guard defer_until is valid only for defer")
        object.__setattr__(self, "action", action)

    @classmethod
    def allow(cls, reason: str = "") -> "GuardDecision":
        return cls("allow", reason)

    @classmethod
    def defer(cls, reason: str = "", until: float | None = None) -> "GuardDecision":
        return cls("defer", reason, until)

    @classmethod
    def skip(cls, reason: str = "") -> "GuardDecision":
        return cls("skip", reason)


def _positive_int(value: int, name: str) -> None:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _seconds(value: float, name: str, *, positive: bool = False) -> None:
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < 0 or (positive and value == 0)):
        sign = "positive" if positive else "nonnegative"
        raise ValueError(f"{name} must be finite and {sign}")


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    busy_delay: float = 30
    no_answer_delay: float = 60
    max_delay: float = 3600
    failed_delay: float | None = None
    leave_message: bool = False

    def __post_init__(self) -> None:
        _positive_int(self.max_attempts, "max_attempts")
        for name in ("busy_delay", "no_answer_delay", "max_delay"):
            _seconds(getattr(self, name), name)
        if self.failed_delay is not None:
            _seconds(self.failed_delay, "failed_delay")
        if type(self.leave_message) is not bool:
            raise ValueError("leave_message must be boolean")

    def delay(self, outcome: str, attempt: int) -> float | None:
        """Seconds from completion, or None for a terminal outcome."""
        _positive_int(attempt, "attempt")
        if attempt >= self.max_attempts:
            return None
        if outcome == State.BUSY:
            return self.busy_delay
        if outcome == State.NO_ANSWER:
            try:
                return min(self.max_delay, math.ldexp(self.no_answer_delay, attempt - 1))
            except OverflowError:
                return self.max_delay
        if outcome == State.FAILED:
            return self.failed_delay
        return None


@dataclass(frozen=True)
class Call:
    campaign: str
    contact_id: int
    phone: str
    variables: dict[str, Any]
    attempt: int
    leave_message: bool
    dispatch_id: int
    recovered: bool = False
    rate_gate_before: float | None = None

    @property
    def idempotency_key(self) -> str:
        # A recovery changes dispatch_id but keeps the logical attempt.
        return f"{self.campaign}:{self.contact_id}:{self.attempt}"


Dialer = Callable[[Call], str | Awaitable[str]]
Guard = Callable[[Call], GuardDecision | str | tuple[str, str] | tuple[str, str, float] | Mapping[str, Any] | Awaitable[Any]]
PreDialDecision = GuardDecision
PreDialGuard = Guard
Path = str | os.PathLike[str]


def _check_country_code(code: str | None) -> None:
    if code is not None and not (isinstance(code, str) and re.fullmatch(r"[1-9][0-9]{0,2}", code)):
        raise ValueError("country code must be 1–3 digits without a leading zero")


def normalize_phone(phone: str, country_code: str | None = "1") -> str:
    """Normalize formatted +/00 numbers or a national number with a known prefix."""
    _check_country_code(country_code)
    phone = phone.strip()
    if not re.fullmatch(r"\+?(?=[0-9(])(?:[0-9 .-]|\([0-9]+\))+(?<=[0-9)])", phone):
        raise ValueError("invalid phone characters")
    digits = re.sub(r"[ .()\-]", "", phone)
    if digits.startswith("+"):
        digits = digits[1:]
    elif digits.startswith("00"):
        digits = digits[2:]
    elif country_code is None:
        raise ValueError("missing international prefix")
    elif digits.startswith("0"):
        raise ValueError("use international format without a trunk prefix")
    elif not (country_code == "1" and len(digits) == 11 and digits.startswith("1")):
        digits = country_code + digits
    if (not re.fullmatch(r"[1-9][0-9]{7,14}", digits)
            or (digits.startswith("1") and len(digits) != 11)):
        raise ValueError("invalid phone length or country prefix")
    return "+" + digits


def _payload(row: dict[str, str]) -> str:
    raw = row.pop("variables", "").strip()
    try:
        variables = json.loads(raw) if raw else {}
        if not isinstance(variables, dict) or variables.keys() & row.keys():
            raise ValueError
        variables.update(row)
        return json.dumps(variables, allow_nan=False)
    except (ValueError, RecursionError) as exc:
        raise ValueError("expected a JSON object with no extra-column conflicts") from exc


_SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS campaigns (
    name TEXT PRIMARY KEY,
    control TEXT NOT NULL DEFAULT 'ACTIVE' CHECK(control IN ('ACTIVE','PAUSED','CANCELLED')),
    policy TEXT NOT NULL,
    country_code TEXT,
    rate REAL NOT NULL,
    next_start REAL
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    campaign TEXT NOT NULL REFERENCES campaigns(name),
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS campaign_events ON events(campaign, seq);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    campaign TEXT NOT NULL REFERENCES campaigns(name),
    phone TEXT NOT NULL,
    variables TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'PENDING' CHECK(state IN
        ('PENDING','DIALING','COMPLETED','BUSY','NO_ANSWER','VOICEMAIL','FAILED','CANCELLED')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at REAL,
    lease_until REAL,
    dispatch_id INTEGER REFERENCES events(seq),
    UNIQUE(campaign, phone),
    CHECK((state = 'DIALING') = (lease_until IS NOT NULL)),
    CHECK((state = 'DIALING') = (dispatch_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS due ON contacts(campaign, next_at, id) WHERE next_at IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS in_flight ON contacts(campaign) WHERE state = 'DIALING';
"""


class BatchScheduler:
    """Use a separate instance/SQLite connection in each thread or process."""

    def __init__(
        self, database: Path, *, clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Any] = asyncio.sleep, events: TextIO | None = None,
        lease_seconds: float = 120, poll_interval: float = 1, guard: Guard | None = None,
        pre_dial_guard: Guard | None = None,
    ) -> None:
        _seconds(lease_seconds, "lease_seconds", positive=True)
        _seconds(poll_interval, "poll_interval", positive=True)
        self.clock = clock
        self.sleep = sleep
        self.events = events
        if guard is not None and pre_dial_guard is not None:
            raise TypeError("pass guard or pre_dial_guard, not both")
        guard = guard if guard is not None else pre_dial_guard
        if guard is not None and not callable(guard):
            raise TypeError("guard must be callable")
        self.guard = guard
        self.lease_seconds = lease_seconds
        self.poll_interval = poll_interval
        self._db = sqlite3.connect(database, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> BatchScheduler:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _progress_fields(self, campaign: str, now: float) -> dict[str, Any]:
        campaign_row = self._db.execute(
            "SELECT control, rate, next_start FROM campaigns WHERE name=?", (campaign,)
        ).fetchone()
        if campaign_row is None:
            raise ValueError(f"unknown campaign {campaign!r}")
        total = self._db.execute(
            "SELECT COUNT(*) FROM contacts WHERE campaign=?", (campaign,)
        ).fetchone()[0]
        terminal = self._db.execute(
            """SELECT COUNT(*) FROM contacts
               WHERE campaign=? AND state IN ('COMPLETED','BUSY','NO_ANSWER',
                   'VOICEMAIL','FAILED','CANCELLED') AND next_at IS NULL""",
            (campaign,),
        ).fetchone()[0]
        remaining = total - terminal
        dialing = self._db.execute(
            "SELECT COUNT(*) FROM contacts WHERE campaign=? AND state='DIALING'",
            (campaign,),
        ).fetchone()[0]
        progress_pct = 100.0 if total == 0 else (terminal * 100.0 / total)
        estimate: float | None
        if remaining == 0:
            estimate = 0.0
        elif campaign_row["control"] != "ACTIVE":
            estimate = None
        else:
            due_rows = self._db.execute(
                """SELECT next_at AS due FROM contacts
                   WHERE campaign=? AND next_at IS NOT NULL""", (campaign,),
            ).fetchall()
            first_due = min((row["due"] for row in due_rows if row["due"] is not None),
                            default=now)
            if campaign_row["next_start"] is not None:
                first_due = max(first_due, campaign_row["next_start"])
            estimate = max(0.0, float(first_due) - now)
            queued_remaining = max(0, remaining - dialing)
            estimate += max(0, queued_remaining - 1) / float(campaign_row["rate"])
        return {
            "progress_pct": round(progress_pct, 6),
            "estimated_remaining_seconds": None if estimate is None else round(estimate, 6),
        }

    @contextmanager
    def _transaction(self, campaign: str):
        """Serialize claim/control changes. Publish only after the journal commits."""
        pending = []
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            now = float(self.clock())

            def record(kind: str, **fields: Any) -> int:
                cursor = self._db.execute(
                    "INSERT INTO events(campaign, at, kind, data) VALUES (?,?,?,?)",
                    (campaign, now, kind, json.dumps(fields, allow_nan=False)),
                )
                pending.append(dict(seq=cursor.lastrowid, campaign=campaign,
                                    at=now, kind=kind, **fields))
                return cursor.lastrowid

            yield now, record
            for event in pending:
                event.update(self._progress_fields(campaign, now))
                payload = {key: value for key, value in event.items()
                           if key not in {"seq", "campaign", "at", "kind"}}
                self._db.execute(
                    "UPDATE events SET data=? WHERE seq=?",
                    (json.dumps(payload, allow_nan=False), event["seq"]),
                )
        if self.events is not None:
            for event in pending:
                print(json.dumps(event, allow_nan=False), file=self.events, flush=True)

    def _campaign(self, name: str) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM campaigns WHERE name=?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"unknown campaign {name!r}")
        return row

    def iter_events(self, campaign: str, after: int = 0) -> Iterator[dict[str, Any]]:
        """Replay a bounded snapshot without holding a read lock across yields."""
        self._campaign(campaign)
        end = self._db.execute(
            "SELECT MAX(seq) FROM events WHERE campaign=?", (campaign,)
        ).fetchone()[0]
        while end is not None and after < end:
            rows = self._db.execute(
                """SELECT * FROM events WHERE campaign=? AND seq>? AND seq<=?
                   ORDER BY seq LIMIT 256""", (campaign, after, end)
            ).fetchall()
            if not rows:
                break
            for row in rows:
                yield dict(seq=row["seq"], campaign=campaign, at=row["at"],
                           kind=row["kind"], **json.loads(row["data"]))
            after = rows[-1]["seq"]

    def import_csv(
        self, campaign: str, source: Path | TextIO, *, country_code: str | None = "1",
        policy: RetryPolicy | None = None, rate: float = 1,
    ) -> dict[str, Any]:
        """Append new contacts atomically. First valid row wins, including on reimport."""
        if not campaign.strip():
            raise ValueError("campaign must be nonempty")
        _check_country_code(country_code)
        _seconds(rate, "rate", positive=True)
        if not math.isfinite(1 / rate):
            raise ValueError("rate interval must be finite")
        config = json.dumps(asdict(policy or RetryPolicy()))
        stream = (open(source, encoding="utf-8-sig", newline="")
                  if isinstance(source, (str, os.PathLike)) else nullcontext(source))
        inserted = duplicates = 0
        errors = []
        with stream as handle, self._transaction(campaign) as (now, record):
            reader = csv.reader(handle, strict=True)
            header = [h.lstrip("\ufeff").strip() for h in next(reader, [])]
            if "phone" not in header or "" in header or len(set(header)) != len(header):
                raise ValueError("CSV requires distinct, nonempty headers including phone")
            self._db.execute(
                """INSERT INTO campaigns(name, policy, country_code, rate) VALUES (?,?,?,?)
                   ON CONFLICT(name) DO NOTHING""", (campaign, config, country_code, rate),
            )
            current = self._campaign(campaign)
            if current["control"] == "CANCELLED":
                raise ValueError("cannot import into a cancelled campaign")
            if (current["country_code"] != country_code or current["rate"] != rate
                    or json.loads(current["policy"]) != json.loads(config)):
                raise ValueError("reimport requires the original campaign settings")
            for values in reader:
                if not values:
                    continue
                try:
                    if len(values) != len(header):
                        raise ValueError("wrong number of CSV fields")
                    row = dict(zip(header, values))
                    phone = normalize_phone(row.pop("phone"), country_code)
                    payload = _payload(row)
                except ValueError as exc:
                    errors.append({"line": reader.line_num, "reason": str(exc)})
                    continue
                cursor = self._db.execute(
                    """INSERT INTO contacts(campaign, phone, variables, next_at)
                       VALUES (?,?,?,?) ON CONFLICT(campaign, phone) DO NOTHING""",
                    (campaign, phone, payload, now),
                )
                inserted += cursor.rowcount
                duplicates += 1 - cursor.rowcount
            stats = dict(inserted=inserted, duplicates=duplicates, invalid=len(errors))
            record("imported", **stats)
        return {**stats, "errors": errors}

    def pause(self, campaign: str) -> None:
        self._control(campaign, "PAUSED")

    def resume(self, campaign: str) -> None:
        self._control(campaign, "ACTIVE")

    def cancel(self, campaign: str) -> None:
        self._control(campaign, "CANCELLED")

    def _control(self, campaign: str, control: str) -> None:
        with self._transaction(campaign) as (_, record):
            current = self._campaign(campaign)["control"]
            if control == current:
                return
            if current == "CANCELLED":
                raise ValueError("cancelled campaigns cannot be reactivated")
            self._db.execute("UPDATE campaigns SET control=? WHERE name=?", (control, campaign))
            cancelled_count = 0
            if control == "CANCELLED":
                cancelled_count = self._db.execute(
                    """UPDATE contacts SET state='CANCELLED', next_at=NULL,
                       lease_until=NULL, dispatch_id=NULL
                       WHERE campaign=? AND (next_at IS NOT NULL OR state='DIALING')""",
                    (campaign,),
                ).rowcount
            record({"ACTIVE": "resumed", "PAUSED": "paused", "CANCELLED": "cancelled"}[control],
                   **({"cancelled_count": cancelled_count} if control == "CANCELLED" else {}))

    def _claim(self, campaign: str) -> Call | float | None:
        """Return a committed call, seconds to wait, or None if stopped or drained."""
        with self._transaction(campaign) as (now, record):
            config = self._campaign(campaign)
            if config["control"] != "ACTIVE":
                return None
            row = self._db.execute(
                "SELECT * FROM contacts WHERE campaign=? AND state='DIALING'", (campaign,)
            ).fetchone()
            recovering = row is not None
            if recovering:
                due = row["lease_until"]
            else:
                row = self._db.execute(
                    """SELECT * FROM contacts WHERE campaign=? AND next_at IS NOT NULL
                       ORDER BY next_at, id LIMIT 1""", (campaign,)
                ).fetchone()
                if row is None:
                    return None
                due = row["next_at"]
            if config["next_start"] is not None:
                due = max(due, config["next_start"])
            if due > now:
                return due - now

            attempt = row["attempts"] if recovering else row["attempts"] + 1
            lease = now + self.lease_seconds
            dispatch_id = record("recovered" if recovering else "dialing",
                                 contact_id=row["id"], attempt=attempt, lease_until=lease)
            self._db.execute(
                """UPDATE contacts SET state='DIALING', attempts=?, next_at=NULL,
                   lease_until=?, dispatch_id=? WHERE id=?""",
                (attempt, lease, dispatch_id, row["id"]),
            )
            self._db.execute("UPDATE campaigns SET next_start=? WHERE name=?",
                             (now + 1 / config["rate"], campaign))
            return Call(campaign, row["id"], row["phone"], json.loads(row["variables"]),
                        attempt, json.loads(config["policy"])["leave_message"], dispatch_id,
                        recovered=recovering, rate_gate_before=config["next_start"])

    @staticmethod
    def _normalize_guard_decision(value: Any) -> GuardDecision:
        if isinstance(value, GuardDecision):
            return value
        if isinstance(value, str):
            return GuardDecision(value)
        if isinstance(value, Mapping):
            action = value.get("action")
            reason = value.get("reason", "")
            until = value.get("defer_until", value.get("until"))
            return GuardDecision(action, reason, until)
        if isinstance(value, (tuple, list)) and len(value) in (2, 3):
            action, reason = value[0], value[1]
            until = value[2] if len(value) == 3 else None
            return GuardDecision(action, reason, until)
        raise ValueError("guard must return allow, defer, or skip with a reason")

    def _guard_finish(self, call: Call, decision: GuardDecision) -> None:
        with self._transaction(call.campaign) as (now, record):
            if decision.action == "defer":
                next_at = decision.defer_until
                if next_at is None or next_at <= now:
                    next_at = now + self.poll_interval
                kind = "guard_deferred"
                state = State.PENDING.value
            else:
                next_at = None
                kind = "guard_skipped"
                state = State.CANCELLED.value
            updated = self._db.execute(
                """UPDATE contacts SET state=?, attempts=?, next_at=?, lease_until=NULL,
                   dispatch_id=NULL WHERE id=? AND dispatch_id=? AND state='DIALING'""",
                (state, call.attempt - 1, next_at, call.contact_id, call.dispatch_id),
            ).rowcount
            if updated:
                self._db.execute("UPDATE campaigns SET next_start=? WHERE name=?",
                                 (call.rate_gate_before, call.campaign))
            record(kind if updated else "guard_ignored", contact_id=call.contact_id,
                   attempt=call.attempt, dispatch_id=call.dispatch_id,
                   action=decision.action, reason=decision.reason,
                   next_at=next_at if updated else None)

    def _finish(self, call: Call, outcome: State, error: str | None) -> None:
        with self._transaction(call.campaign) as (now, record):
            policy = RetryPolicy(**json.loads(self._campaign(call.campaign)["policy"]))
            delay = policy.delay(outcome, call.attempt)
            next_at = None if delay is None else now + delay
            # A late callback cannot overwrite a cancellation or a newer dispatch.
            updated = self._db.execute(
                """UPDATE contacts SET state=?, next_at=?, lease_until=NULL, dispatch_id=NULL
                   WHERE id=? AND dispatch_id=? AND state='DIALING'""",
                (outcome.value, next_at, call.contact_id, call.dispatch_id),
            ).rowcount
            record("result" if updated else "ignored", contact_id=call.contact_id,
                   attempt=call.attempt, dispatch_id=call.dispatch_id, outcome=outcome.value,
                   next_at=next_at if updated else None, error=error)

    async def run_async(
        self, campaign: str, dialer: Dialer, *, wait: bool = True, limit: int | None = None,
        guard: Guard | None = None, pre_dial_guard: Guard | None = None,
    ) -> dict[str, Any]:
        """Run serially until drained, paused, cancelled, limited, or waiting is disabled."""
        if not callable(dialer):
            raise TypeError("dialer must be callable")
        if limit is not None:
            _positive_int(limit, "limit")
        if guard is not None and pre_dial_guard is not None:
            raise TypeError("pass guard or pre_dial_guard, not both")
        selected_guard = guard if guard is not None else pre_dial_guard
        effective_guard = self.guard if selected_guard is None else selected_guard
        if effective_guard is not None and not callable(effective_guard):
            raise TypeError("guard must be callable")
        dispatched = 0
        while limit is None or dispatched < limit:
            step = self._claim(campaign)
            if step is None:
                break
            if isinstance(step, float):
                if not wait:
                    break
                pause = self.sleep(min(step, self.poll_interval))
                if inspect.isawaitable(pause):
                    await pause
                continue

            if effective_guard is not None:
                try:
                    decision = effective_guard(step)
                    if inspect.isawaitable(decision):
                        decision = await decision
                    decision = self._normalize_guard_decision(decision)
                except Exception as exc:
                    decision = GuardDecision.skip(f"guard_error:{type(exc).__name__}")
                if decision.action != "allow":
                    self._guard_finish(step, decision)
                    dispatched += 1
                    await asyncio.sleep(0)
                    continue

            error = None
            try:
                result = dialer(step)
                if inspect.isawaitable(result):
                    result = await result
                outcome = State(result.strip().upper())
                if outcome not in OUTCOMES:
                    raise ValueError("unsupported dialer outcome")
            except Exception as exc:
                # Don't journal provider messages. Interrupts leave a recoverable lease.
                outcome, error = State.FAILED, type(exc).__name__
            self._finish(step, outcome, error)
            dispatched += 1
            await asyncio.sleep(0)
        return self.summary(campaign)

    def run(
        self, campaign: str, dialer: Dialer, *, wait: bool = True, limit: int | None = None,
        guard: Guard | None = None, pre_dial_guard: Guard | None = None,
    ) -> dict[str, Any]:
        """Synchronous entry point. Inside an event loop, await run_async instead."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("use await run_async() inside an event loop")
        return asyncio.run(self.run_async(campaign, dialer, wait=wait, limit=limit,
                                          guard=guard, pre_dial_guard=pre_dial_guard))

    def summary(self, campaign: str) -> dict[str, Any]:
        """One consistent snapshot. Attempt counts are grouped by current contact state."""
        now = float(self.clock())
        rows = self._db.execute(
            """SELECT c.control, c.next_start, t.state, COUNT(t.id) AS contacts,
                      SUM(t.attempts) AS attempts, COUNT(t.next_at) AS scheduled,
                      MIN(t.next_at) AS due, MIN(t.lease_until) AS lease
               FROM campaigns AS c LEFT JOIN contacts AS t ON t.campaign=c.name
               WHERE c.name=? GROUP BY t.state""", (campaign,),
        ).fetchall()
        if not rows:
            raise ValueError(f"unknown campaign {campaign!r}")
        states = {s.value: dict(contacts=0, attempts=0, scheduled=0, terminal=0)
                  for s in State}
        due = []
        lease = None
        for row in rows:
            state = row["state"]
            if state is None:
                continue
            if row["due"] is not None:
                due.append(row["due"])
            if state == State.DIALING:
                lease = row["lease"]
            states[state] = dict(
                contacts=row["contacts"], attempts=row["attempts"], scheduled=row["scheduled"],
                terminal=0 if state == State.DIALING else row["contacts"] - row["scheduled"],
            )
        totals = {key: sum(group[key] for group in states.values())
                  for key in ("contacts", "attempts", "scheduled", "terminal")}
        status = rows[0]["control"]
        if status == "ACTIVE" and totals["terminal"] == totals["contacts"]:
            status = "FINISHED"
        next_at = lease if lease is not None else min(due, default=None)
        rate_gate = rows[0]["next_start"]
        if next_at is not None and rate_gate is not None:
            next_at = max(rate_gate, next_at)
        progress = self._progress_fields(campaign, now)
        return dict(campaign=campaign, status=status, total=totals["contacts"],
                    attempts=totals["attempts"], scheduled=totals["scheduled"],
                    terminal=totals["terminal"], cancelled_count=states[State.CANCELLED.value]["contacts"],
                    next_at=next_at, states=states, **progress)

    def report(self, campaign: str, format: str = "json") -> str:
        snapshot = self.summary(campaign)
        if format == "json":
            return json.dumps(snapshot, indent=2) + "\n"
        rows = [["state", "contacts", "attempts", "scheduled", "terminal"]]
        for state, group in snapshot["states"].items():
            rows.append([state, *(str(group[key]) for key in rows[0][1:])])
        rows.append(["TOTAL", str(snapshot["total"]), str(snapshot["attempts"]),
                     str(snapshot["scheduled"]), str(snapshot["terminal"])])
        if format == "csv":
            output = io.StringIO()
            csv.writer(output, lineterminator="\n").writerows(rows)
            return output.getvalue()
        if format == "markdown":
            rows.insert(1, ["---", "---:", "---:", "---:", "---:"])
            return "".join("| " + " | ".join(row) + " |\n" for row in rows)
        raise ValueError("format must be json, csv or markdown")


def _load_dialer(spec: str) -> Dialer:
    module, separator, name = spec.partition(":")
    if not separator or not name.isidentifier() or not all(p.isidentifier() for p in module.split(".")):
        raise ValueError("dialer must be module:function")
    callback = getattr(importlib.import_module(module), name, None)
    if not callable(callback):
        raise ValueError("dialer must resolve to a callable")
    return callback


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="SQLite database path")
    commands = parser.add_subparsers(dest="command", required=True)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("campaign")
    create = commands.add_parser("import", parents=[shared], help="append contacts from CSV")
    create.add_argument("source", help="CSV path, or - for stdin")
    create.add_argument("--country-code", default="1", help="national prefix, or + for international only")
    create.add_argument("--rate", type=float, default=1, help="maximum starts per second")
    create.add_argument("--max-attempts", type=int, default=RetryPolicy.max_attempts)
    create.add_argument("--busy-delay", type=float, default=RetryPolicy.busy_delay)
    create.add_argument("--no-answer-delay", type=float, default=RetryPolicy.no_answer_delay)
    create.add_argument("--max-delay", type=float, default=RetryPolicy.max_delay)
    create.add_argument("--failed-delay", type=float)
    create.add_argument("--leave-message", action="store_true")
    run = commands.add_parser("run", parents=[shared], help="drain runnable work and emit JSONL")
    provider = run.add_mutually_exclusive_group(required=True)
    provider.add_argument("--dialer", metavar="MODULE:FUNCTION")
    provider.add_argument("--simulate", type=str.upper, choices=[s.value for s in OUTCOMES])
    run.add_argument("--due-only", action="store_true", help="return instead of sleeping")
    run.add_argument("--limit", type=int, help="maximum dispatches in this run")
    run.add_argument("--lease-seconds", type=float, default=120)
    for command in ("status", "pause", "resume", "cancel"):
        commands.add_parser(command, parents=[shared])
    report = commands.add_parser("report", parents=[shared], help="print summary")
    report.add_argument("--format", choices=("json", "csv", "markdown"), default="json")
    events = commands.add_parser("events", parents=[shared], help="replay the JSONL journal")
    events.add_argument("--after", type=int, default=0, help="exclusive event sequence number")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    campaign = args.campaign
    try:
        with BatchScheduler(
            args.db, events=sys.stdout if args.command == "run" else None,
            lease_seconds=getattr(args, "lease_seconds", 120),
        ) as scheduler:
            if args.command == "import":
                policy = RetryPolicy(
                    max_attempts=args.max_attempts, busy_delay=args.busy_delay,
                    no_answer_delay=args.no_answer_delay, max_delay=args.max_delay,
                    failed_delay=args.failed_delay, leave_message=args.leave_message,
                )
                stats = scheduler.import_csv(
                    campaign, sys.stdin if args.source == "-" else args.source,
                    country_code=None if args.country_code == "+" else args.country_code,
                    policy=policy, rate=args.rate,
                )
                print(json.dumps(stats))
            elif args.command == "run":
                if args.dialer is None:
                    def dialer(call: Call) -> str:
                        return args.simulate
                else:
                    dialer = _load_dialer(args.dialer)
                scheduler.run(campaign, dialer, wait=not args.due_only, limit=args.limit)
            elif args.command == "events":
                for event in scheduler.iter_events(campaign, args.after):
                    print(json.dumps(event))
            elif args.command == "report":
                sys.stdout.write(scheduler.report(campaign, args.format))
            else:
                if args.command != "status":
                    getattr(scheduler, args.command)(campaign)
                print(json.dumps(scheduler.summary(campaign)))
    except (ValueError, ImportError, OSError, csv.Error, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
