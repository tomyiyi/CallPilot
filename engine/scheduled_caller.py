"""Persistent outbound call scheduling and advisory pre-flight checks."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


UTC = timezone.utc
LEAD = timedelta(minutes=5)
CHECKS = ("bluetooth", "proxy", "quota")
POLICIES = ("skip_stale", "fire_within_grace_window")
STATUS_ZH = {"active": "已启用", "paused": "已暂停", "cancelled": "已取消", "completed": "已完成"}
HOOK_PHASES = ("check", "dial", "notify")
Hook = Callable[[dict], object]
ISO_TIMESTAMP = re.compile(
    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2})(?::(\d{2})(?:[.,](\d+))?)?"
    r"(Z|[+-]\d{2}:?[0-5]\d)?", re.ASCII
)


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError("invalid timezone") from exc


def _instant(value: str | datetime, local_zone: ZoneInfo | None = None) -> datetime:
    if isinstance(value, str):
        match = ISO_TIMESTAMP.fullmatch(value)
        if not match:
            raise ValueError("expected an ISO timestamp with a time")
        # Python 3.10 accepts fewer ISO variants than 3.11 and newer.
        base, seconds, fraction, offset = match.groups("")
        if offset == "Z":
            offset = "+00:00"
        elif len(offset) == 5:
            offset = offset[:3] + ":" + offset[3:]
        value = datetime.fromisoformat(
            f"{base}:{seconds or '00'}.{fraction[:6].ljust(6, '0')}{offset}"
        )
    if not isinstance(value, datetime):
        raise ValueError("expected a timestamp")
    if value.tzinfo is None:
        if local_zone is None:
            raise ValueError("clock time must include a UTC offset")
        value = value.replace(tzinfo=local_zone)
        if value.astimezone(UTC).astimezone(local_zone) != value:
            raise ValueError("nonexistent local time")
    return value.astimezone(UTC)


def _now(value: str | datetime | None) -> datetime:
    return datetime.now(UTC) if value is None else _instant(value)


def _iso(value: datetime) -> str:
    # Fixed width UTC strings sort chronologically, including fractional seconds.
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _schedule_item(row) -> dict:
    """Derive display fields from the persisted state and the schedule's own zone."""
    local = None
    if row["next_run"] is not None:
        local = _instant(row["next_run"]).astimezone(_zone(row["timezone"])).isoformat()
    return dict(row, next_run_local=local, status_zh=STATUS_ZH[row["state"]])


def _field(spec: str, low: int, high: int, *, sunday_alias: bool = False) -> set[int]:
    values = set()
    for item in spec.split(","):
        match = re.fullmatch(r"(\*|[0-9]+)(?:-([0-9]+))?(?:/([0-9]+))?", item)
        if not match:
            raise ValueError("invalid cron field")
        first, last, stride = match.groups()
        if first == "*" and last:
            raise ValueError("invalid cron range")
        start = low if first == "*" else int(first)
        end = int(last) if last else (high if first == "*" or stride else start)
        step = int(stride or 1)
        if step < 1 or not (low <= start <= high and low <= end <= high):
            raise ValueError("cron value out of range")
        # A descending range wraps across the field boundary, e.g. 22-2.
        span = high - low + 1
        if sunday_alias:
            span -= 1  # 7 and 0 denote the same day, even within a stepped range.
        if end < start:
            end += span
        values.update(low + (n - low) % span for n in range(start, end + 1, step))
    return values


class CronExpression:
    """Five numeric fields evaluated in local wall time, with Sunday = 0 or 7."""

    def __init__(self, expression: str, timezone: str = "Asia/Shanghai"):
        if not isinstance(expression, str):
            raise ValueError("expected a cron expression")
        fields = expression.split()
        if len(fields) != 5:
            raise ValueError("expected five cron fields")
        minute, hour, dom, month, dow = fields
        self.zone = _zone(timezone)
        self.minutes = sorted(_field(minute, 0, 59))
        self.hours = sorted(_field(hour, 0, 23))
        self.days = _field(dom, 1, 31)
        self.months = _field(month, 1, 12)
        self.weekdays = _field(dow, 0, 7, sunday_alias=True)
        self.either_day = not (dom.startswith("*") or dow.startswith("*"))

    def _matches(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        dom = day.day in self.days
        dow = day.isoweekday() % 7 in self.weekdays
        return (dom or dow) if self.either_day else (dom and dow)

    def _find(self, instant: datetime, forward: bool) -> datetime:
        local = instant.astimezone(self.zone)
        day = local.date()
        hours = self.hours if forward else self.hours[::-1]
        minutes = self.minutes if forward else self.minutes[::-1]
        direction = timedelta(days=1 if forward else -1)
        # A Gregorian cycle bounds the search even for impossible dates.
        for _ in range(146097):
            if self._matches(day):
                for hour in hours:
                    if day == local.date() and not local.fold:
                        if (forward and hour < local.hour) or (not forward and hour > local.hour):
                            continue
                    for minute in minutes:
                        wall = datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.zone)
                        candidate = wall.astimezone(UTC)
                        if forward and candidate <= instant:
                            continue
                        if not forward and candidate > instant:
                            continue
                        # Ignore gaps and use the first occurrence of an ambiguous minute.
                        if candidate.astimezone(self.zone) == wall:
                            return wall
            if day == (date.max if forward else date.min):
                break
            day += direction
        raise ValueError("cron has no matching date")

    def next_after(self, instant: str | datetime) -> datetime:
        """Return the first matching local minute strictly after an instant."""
        return self._find(_instant(instant), True)

    def previous_or_at(self, instant: str | datetime) -> datetime:
        """Find the latest eligible slot without replaying a backlog minute by minute."""
        return self._find(_instant(instant), False)


class ScheduleStore:
    """Use a separate store/SQLite connection for each polling thread or process."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY, target TEXT NOT NULL, at TEXT, cron TEXT,
                timezone TEXT NOT NULL, policy TEXT NOT NULL, grace_seconds INTEGER NOT NULL,
                state TEXT NOT NULL, next_run TEXT,
                CHECK ((at IS NULL) != (cron IS NULL))
            );
            CREATE INDEX IF NOT EXISTS pending ON schedules (state, next_run);
            CREATE TABLE IF NOT EXISTS claims (
                schedule_id TEXT NOT NULL, scheduled_for TEXT NOT NULL, phase TEXT NOT NULL,
                PRIMARY KEY (schedule_id, scheduled_for, phase)
            ) WITHOUT ROWID;
        """)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def create(self, target: str, *, at: str | datetime | None = None,
               cron: str | None = None, timezone: str = "Asia/Shanghai",
               policy: str = "fire_within_grace_window", grace_seconds: int = 300,
               now: str | datetime | None = None) -> dict:
        if not isinstance(target, str) or not target.strip():
            raise ValueError("target is required")
        if (at is None) == (cron is None):
            raise ValueError("provide exactly one of at or cron")
        if policy not in POLICIES:
            raise ValueError("invalid missed schedule policy")
        if type(grace_seconds) is not int or not 0 <= grace_seconds < 2**63:
            raise ValueError("grace_seconds must be a nonnegative SQLite integer")
        zone = _zone(timezone)
        clock = _now(now)
        if at is not None:
            first = _iso(_instant(at, zone))
        else:
            first = _iso(CronExpression(cron, timezone).next_after(clock))
        schedule = dict(id=uuid4().hex, target=target.strip(), at=first if at is not None else None,
                        cron=cron, timezone=timezone, policy=policy, grace_seconds=grace_seconds,
                        state="active", next_run=first)
        self.db.execute("""
            INSERT INTO schedules
                (id, target, at, cron, timezone, policy, grace_seconds, state, next_run)
            VALUES (:id, :target, :at, :cron, :timezone, :policy, :grace_seconds, :state, :next_run)
        """, schedule)
        return _schedule_item(schedule)

    def list(self) -> list[dict]:
        return [_schedule_item(row) for row in self.db.execute("SELECT * FROM schedules ORDER BY rowid")]

    def _transition(self, schedule_id: str, state: str) -> dict:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
            if row is None:
                raise ValueError("schedule not found")
            if row["state"] == state:
                return _schedule_item(row)
            if row["state"] in ("cancelled", "completed"):
                raise ValueError("schedule is terminal")
            next_run = None if state == "cancelled" else row["next_run"]
            self.db.execute("UPDATE schedules SET state=?, next_run=? WHERE id=?",
                            (state, next_run, schedule_id))
            return _schedule_item(dict(row, state=state, next_run=next_run))

    def pause(self, schedule_id: str) -> dict:
        return self._transition(schedule_id, "paused")

    def resume(self, schedule_id: str) -> dict:
        return self._transition(schedule_id, "active")

    def cancel(self, schedule_id: str) -> dict:
        return self._transition(schedule_id, "cancelled")

    def _pending(self, through: datetime) -> list[sqlite3.Row]:
        return self.db.execute("""
            SELECT * FROM schedules WHERE state='active' AND next_run <= ? ORDER BY next_run, id
        """, (_iso(through),)).fetchall()

    @staticmethod
    def _slot(row, when: datetime) -> dict:
        stamp = _iso(when)
        return dict(schedule_id=row["id"], slot_id=row["id"] + "@" + stamp,
                    target=row["target"], scheduled_for=stamp, timezone=row["timezone"])

    def _decisions(self, clock: datetime):
        for row in self._pending(clock):
            first = _instant(row["next_run"])
            when, following = first, None
            if row["cron"]:
                cron = CronExpression(row["cron"], row["timezone"])
                when = cron.previous_or_at(clock).astimezone(UTC)
                following = _iso(cron.next_after(clock))
            late = (clock - when).total_seconds()
            allowed = row["grace_seconds"] if row["policy"] == "fire_within_grace_window" else 0
            slot = self._slot(row, when)
            slot.update(action="dial" if late <= allowed else "skip", late_seconds=late)
            if first < when:
                slot["coalesced_from"] = row["next_run"]
            yield slot, row["next_run"], following

    def due(self, now: str | datetime | None = None) -> list[dict]:
        """Preview due decisions without claiming or advancing any schedule."""
        return [slot for slot, _, _ in self._decisions(_now(now))]

    def _claim(self, slot: dict, phase: str, expected: str, following: str | None = None) -> bool:
        # Serialize claims across processes. Commit before any external operation.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            claimed = self.db.execute("""
                INSERT OR IGNORE INTO claims (schedule_id, scheduled_for, phase)
                SELECT id, ?, ? FROM schedules WHERE id=? AND state='active' AND next_run=?
            """, (slot["scheduled_for"], phase, slot["schedule_id"], expected))
            if not claimed.rowcount:
                return False
            if phase == "execution":
                state = "active" if following else "completed"
                self.db.execute("UPDATE schedules SET state=?, next_run=? WHERE id=?",
                                (state, following, slot["schedule_id"]))
            return True

    def _preflights(self, clock: datetime):
        limit = clock + LEAD
        for row in self._pending(limit):
            when = _instant(row["next_run"])
            if when <= clock:
                continue
            cron = CronExpression(row["cron"], row["timezone"]) if row["cron"] else None
            # Several slots can be in the five-minute window for dense cron rules.
            while when <= limit:
                slot = self._slot(row, when)
                if self._claim(slot, "preflight", row["next_run"]):
                    yield slot
                if cron is None:
                    break
                when = cron.next_after(when).astimezone(UTC)

    def tick(self, now: str | datetime | None = None, *, check: Hook | None = None,
             dial: Hook | None = None, notify: Hook | None = None) -> dict:
        """Consume due work and return JSON-ready calls, skips, checks and alerts."""
        clock = _now(now)
        result = dict(calls=[], skipped=[], preflights=[], notifications=[], errors=[])

        def invoke(hook, payload, phase, slot_id):
            try:
                hook(payload)
            except Exception:
                result["errors"].append(dict(slot_id=slot_id, phase=phase))
                return False
            return True

        for slot, expected, following in self._decisions(clock):
            if not self._claim(slot, "execution", expected, following):
                continue
            if slot["action"] == "skip":
                result["skipped"].append(slot)
                continue
            status = "requested"
            if dial is not None:
                dispatched = invoke(dial, slot.copy(), "dial", slot["slot_id"])
                status = "dispatched" if dispatched else "failed"
            result["calls"].append(dict(slot, status=status))

        if check is not None:
            for slot in self._preflights(clock):
                try:
                    checks = check(slot.copy())
                    if not isinstance(checks, Mapping) or any(
                        type(checks[k]) is not bool for k in CHECKS
                    ):
                        raise ValueError("expected three boolean readiness checks")
                    failed = [k for k in CHECKS if not checks[k]]
                except Exception:
                    failed = ["check_error"]
                    result["errors"].append(dict(slot_id=slot["slot_id"], phase="check"))
                result["preflights"].append(dict(slot, ready=not failed, failed_checks=failed))
                if failed:
                    alert = _notification(slot, failed)
                    result["notifications"].append(alert)
                    if notify is not None:
                        invoke(notify, alert, "notify", slot["slot_id"])
        return result


def _notification(slot: dict, failed: list[str]) -> dict:
    local = _instant(slot["scheduled_for"]).astimezone(_zone(slot["timezone"]))
    labels = {"bluetooth": "Bluetooth", "proxy": "proxy", "quota": "quota",
              "check_error": "readiness check unavailable"}
    problems = ", ".join(labels[key] for key in failed)
    return dict(identifier="preflight:" + slot["slot_id"], categoryIdentifier="CALL_PREFLIGHT",
                title="Scheduled call needs attention",
                body=f"Call at {local:%H:%M %Z} · {problems}",
                userInfo=dict(schedule_id=slot["schedule_id"], slot_id=slot["slot_id"],
                              scheduled_for=slot["scheduled_for"], failed_checks=failed))


def _command(path: str | None, *, read_json: bool = False) -> Hook | None:
    if path is None:
        return None
    if not (os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK)):
        raise ValueError("hook must be an absolute path to an executable file")

    def run(payload: dict):
        completed = subprocess.run(
            [path], input=json.dumps(payload).encode("utf-8"), timeout=15, check=True,
            stdout=subprocess.PIPE if read_json else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if read_json:
            return json.loads(completed.stdout)

    return run


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _launchd_plist(args) -> bytes:
    """Render a per-user LaunchAgent without opening SQLite or installing anything."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", args.label):
        raise ValueError("invalid LaunchAgent label")
    if args.db == ":memory:":
        raise ValueError("launchd requires a persistent database path")

    def absolute(path):
        if not path:
            raise ValueError("empty LaunchAgent path")
        return os.path.abspath(os.path.expanduser(path))

    database = absolute(args.db)
    arguments = [sys.executable, os.path.abspath(__file__), "--db", database, "tick"]
    for phase in HOOK_PHASES:
        helper = getattr(args, phase + "_command")
        if helper is not None:
            arguments.extend(["--" + phase + "-command", absolute(helper)])

    log_base = os.path.join("~/Library/Logs", args.label)
    stdout = absolute(args.stdout_path if args.stdout_path is not None else log_base + ".log")
    stderr = absolute(args.stderr_path if args.stderr_path is not None else log_base + ".err.log")
    if database in (stdout, stderr):
        raise ValueError("database and log paths must be different")
    return plistlib.dumps({
        "Label": args.label,
        "ProgramArguments": arguments,
        "RunAtLoad": True,
        "StartInterval": 60,
        "StandardOutPath": stdout,
        "StandardErrorPath": stderr,
        "Umask": 0o077,
    }, fmt=plistlib.FMT_XML)


def _parse(argv):
    parser = _Parser(description=__doc__)
    parser.add_argument("--db", required=True, help="SQLite database path")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("--target", required=True)
    kind = create.add_mutually_exclusive_group(required=True)
    kind.add_argument("--at")
    kind.add_argument("--cron")
    create.add_argument("--timezone", default="Asia/Shanghai")
    create.add_argument("--policy", choices=POLICIES, default="fire_within_grace_window")
    create.add_argument("--grace-seconds", type=int, default=300)
    commands.add_parser("list")
    for name in ("pause", "resume", "cancel"):
        commands.add_parser(name).add_argument("id")
    due = commands.add_parser("due")
    tick = commands.add_parser("tick")
    agent = commands.add_parser("launchd-plist", help="write LaunchAgent XML to stdout")
    agent.add_argument("--label", default="com.callpilot.scheduled-caller")
    agent.add_argument("--stdout-path", "--stdout", metavar="PATH")
    agent.add_argument("--stderr-path", "--stderr", metavar="PATH")
    for subcommand in (create, due, tick):
        subcommand.add_argument("--now", help="override clock with an offset-aware ISO timestamp")
    for subcommand in (tick, agent):
        for phase in HOOK_PHASES:
            subcommand.add_argument("--" + phase + "-command", metavar="PATH")
    return parser.parse_args(argv)


def _execute(args) -> dict:
    with ScheduleStore(args.db) as store:
        if args.command == "create":
            return {"schedule": store.create(
                args.target, at=args.at, cron=args.cron, timezone=args.timezone,
                policy=args.policy, grace_seconds=args.grace_seconds, now=args.now,
            )}
        if args.command == "list":
            return {"schedules": store.list()}
        if args.command == "due":
            return {"due": store.due(args.now)}
        if args.command == "tick":
            return store.tick(args.now, check=_command(args.check_command, read_json=True),
                              dial=_command(args.dial_command), notify=_command(args.notify_command))
        return {"schedule": getattr(store, args.command)(args.id)}


def main(argv=None) -> int:
    try:
        args = _parse(argv)
        if args.command == "launchd-plist":
            xml = _launchd_plist(args)
            sys.stdout.buffer.write(xml)
            return 0
        result = _execute(args)
    except (ValueError, OverflowError, sqlite3.Error, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    ok = not result.get("errors")
    print(json.dumps({"ok": ok, **result}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
