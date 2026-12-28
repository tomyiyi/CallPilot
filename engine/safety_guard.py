#!/usr/bin/env python3
"""Outbound calling safety controls.

The module intentionally uses only Python's standard library.  A
:class:`SafetyGuard` stores call reservations and audit records in SQLite and
can therefore be shared by multiple dialer processes.  All timestamps stored
in the database are UTC ISO-8601 strings.  Daily quota and quiet-hour checks
are evaluated in the configured IANA timezone.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import hmac
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time as time_module
import uuid
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


UTC = timezone.utc
__all__ = [
    "CallDecision",
    "EscalationDecision",
    "GuardConfig",
    "InvalidPhoneNumber",
    "OutboundCallSafetyGuard",
    "SafetyGuard",
    "SafetyGuardError",
    "detect_sensitive_intent",
    "normalize_e164",
    "normalize_number",
    "normalize_phone",
    "normalize_phone_number",
    "main",
]
_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")
_PHONE_SEPARATOR = re.compile(r"[\s().-]")
_MONEY = re.compile(
    r"(?P<symbol>[$€£¥])\s*(?P<amount>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?)(?![0-9])"
    r"|(?P<amount2>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?)(?![0-9])\s*(?:dollars?|usd|euros?|eur|pounds?|gbp)",
    re.IGNORECASE,
)


class SafetyGuardError(Exception):
    """Base class for configuration and input errors raised by this module."""


class InvalidPhoneNumber(SafetyGuardError, ValueError):
    """The supplied value cannot be represented as an E.164 number."""


def normalize_e164(number: str, default_country_code: str | None = None) -> str:
    """Normalize a phone number to E.164 and reject ambiguous values.

    ``+1 (555) 123-4567`` and ``001 555 123 4567`` are accepted.  Local
    numbers require ``default_country_code`` (for example ``"1"``).  Letters,
    extensions, and numbers outside E.164's 7-15 digit range are rejected.
    """

    if not isinstance(number, str):
        raise InvalidPhoneNumber("phone number must be a string")
    value = number.strip()
    if not value:
        raise InvalidPhoneNumber("phone number is empty")
    if any(ch.isalpha() for ch in value):
        raise InvalidPhoneNumber("phone number contains letters or an extension")
    # Permit common formatting characters but do not silently discard arbitrary
    # punctuation, which could hide a malformed or malicious input.
    cleaned = _PHONE_SEPARATOR.sub("", value)
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    elif not cleaned.startswith("+"):
        if default_country_code is None:
            raise InvalidPhoneNumber("local number requires a default country code")
        country = re.sub(r"[^0-9]", "", str(default_country_code))
        if not country or country.startswith("0"):
            raise InvalidPhoneNumber("invalid default country code")
        # Most national dialing plans use a trunk prefix of zero.  Remove one
        # when a caller explicitly supplies a default country code.
        if cleaned.startswith("0"):
            cleaned = cleaned[1:]
        cleaned = "+" + country + cleaned
    if not _E164.fullmatch(cleaned):
        raise InvalidPhoneNumber("phone number is not a valid E.164 number")
    return cleaned


# Friendly aliases for callers that use the more general name.
normalize_phone_number = normalize_e164
normalize_number = normalize_e164
normalize_phone = normalize_e164


def _parse_hhmm(value: str | time) -> time:
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,2}:\d{2}", value.strip()):
        raise ValueError("quiet-hour times must use HH:MM")
    hour, minute = (int(part) for part in value.strip().split(":"))
    if hour > 23 or minute > 59:
        raise ValueError("quiet-hour time is out of range")
    return time(hour, minute)


def _coerce_timezone(name: str | ZoneInfo) -> ZoneInfo:
    if isinstance(name, ZoneInfo):
        return name
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, TypeError) as exc:
        raise ValueError(f"unknown timezone: {name}") from exc


def _ensure_aware(value: datetime | None, tz: ZoneInfo) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=tz).astimezone(UTC)
    return value.astimezone(UTC)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso_datetime(value: str | None, tz: ZoneInfo) -> datetime:
    if not value:
        return datetime.now(UTC)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return _ensure_aware(parsed, tz)


@dataclass(frozen=True)
class GuardConfig:
    """Configuration for :class:`SafetyGuard`.

    ``holiday_dates`` contains local dates in ``YYYY-MM-DD`` form.  When the
    corresponding override flag is enabled, quiet hours are bypassed on those
    dates or on Saturday/Sunday.  Quota, escalation, and cooldown rules remain
    active when a quiet-hours override is used.
    """

    database_path: str | os.PathLike[str] = "safety_guard.sqlite3"
    timezone: str = "UTC"
    max_calls_per_day: int | None = 100
    cooldown_minutes: float = 30.0
    quiet_hours_start: str | time = "21:30"
    quiet_hours_end: str | time = "08:30"
    quiet_hours_enabled: bool = True
    quiet_hours_weekend_override: bool = False
    quiet_hours_holiday_override: bool = False
    holiday_dates: tuple[str, ...] = ()
    force_override_token: str | None = None
    audit_path: str | os.PathLike[str] | None = None
    disclosure_enabled: bool = False
    disclosure_language: str = "en"
    disclosure_organization: str = "our service"
    disclosure_recording: bool = True
    large_payment_threshold: float = 1000.0
    default_country_code: str | None = None

    def __post_init__(self) -> None:
        timezone_value = _coerce_timezone(self.timezone)
        object.__setattr__(self, "timezone", str(timezone_value))
        object.__setattr__(self, "quiet_hours_start", _parse_hhmm(self.quiet_hours_start))
        object.__setattr__(self, "quiet_hours_end", _parse_hhmm(self.quiet_hours_end))
        if self.max_calls_per_day is not None and (
            not isinstance(self.max_calls_per_day, int) or isinstance(self.max_calls_per_day, bool)
            or self.max_calls_per_day < 0
        ):
            raise ValueError("max_calls_per_day must be a non-negative integer or None")
        if (not isinstance(self.cooldown_minutes, (int, float))
                or isinstance(self.cooldown_minutes, bool)
                or not math.isfinite(self.cooldown_minutes)
                or self.cooldown_minutes < 0):
            raise ValueError("cooldown_minutes must be non-negative")
        if (not isinstance(self.large_payment_threshold, (int, float))
                or isinstance(self.large_payment_threshold, bool)
                or not math.isfinite(self.large_payment_threshold)
                or self.large_payment_threshold < 0):
            raise ValueError("large_payment_threshold must be non-negative")
        if self.disclosure_language not in {"en", "zh"}:
            raise ValueError("disclosure_language must be 'en' or 'zh'")
        normalized_holidays: list[str] = []
        holiday_values = (self.holiday_dates,) if isinstance(self.holiday_dates, (str, date)) else self.holiday_dates
        for holiday in holiday_values:
            try:
                if isinstance(holiday, datetime):
                    parsed_holiday = holiday.date()
                else:
                    parsed_holiday = holiday if isinstance(holiday, date) else date.fromisoformat(holiday)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid holiday date: {holiday}") from exc
            normalized_holidays.append(parsed_holiday.isoformat())
        object.__setattr__(self, "holiday_dates", tuple(normalized_holidays))


@dataclass(frozen=True)
class EscalationDecision:
    """Result from sensitive-intent scanning."""

    requires_human_handoff: bool
    categories: tuple[str, ...] = ()
    matched_terms: tuple[str, ...] = ()
    risk_level: str = "none"
    reasons: tuple[str, ...] = ()

    @property
    def require_human_handoff(self) -> bool:
        """Singular spelling retained for integrations using that name."""

        return self.requires_human_handoff

    @property
    def escalate(self) -> bool:
        return self.requires_human_handoff

    @property
    def requires_human(self) -> bool:
        return self.requires_human_handoff

    @property
    def reason(self) -> str:
        return " ".join(self.reasons)

    def to_dict(self) -> dict[str, Any]:
        return {
            "requires_human_handoff": self.requires_human_handoff,
            "require_human_handoff": self.requires_human_handoff,
            "categories": list(self.categories),
            "matched_terms": list(self.matched_terms),
            "risk_level": self.risk_level,
            "reason": self.reason,
            "reasons": list(self.reasons),
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclass(frozen=True)
class CallDecision:
    """Structured result returned by ``check_call`` and ``record_call``."""

    allowed: bool
    reason: str
    normalized_number: str
    daily_calls: int
    daily_quota: int | None
    cooldown_until: str | None = None
    quiet_hours: bool = False
    escalation: EscalationDecision = field(default_factory=lambda: EscalationDecision(False))
    cooldown_overridden: bool = False
    recorded: bool = False

    @property
    def blocked(self) -> bool:
        return not self.allowed

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "blocked": not self.allowed,
            "reason": self.reason,
            "normalized_number": self.normalized_number,
            "daily_calls": self.daily_calls,
            "daily_quota": self.daily_quota,
            "cooldown_until": self.cooldown_until,
            "quiet_hours": self.quiet_hours,
            "cooldown_overridden": self.cooldown_overridden,
            "recorded": self.recorded,
            "escalation": self.escalation.to_dict(),
        }

    def __getitem__(self, key: str) -> Any:
        value = self.to_dict()[key]
        return self.escalation.to_dict() if key == "escalation" else value

    def get(self, key: str, default: Any = None) -> Any:
        if key == "escalation":
            return self.escalation.to_dict()
        return self.to_dict().get(key, default)


def _text_chunks(*values: Any, chunks: Iterable[str] | None = None) -> str:
    parts: list[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, (list, tuple, set)):
            parts.extend(str(item) for item in value)
        else:
            parts.append(str(value))
    if chunks is not None:
        parts.extend(str(item) for item in chunks)
    return " ".join(parts)


def detect_sensitive_intent(
    prompt: str | None = None,
    transcript: str | None = None,
    chunks: Iterable[str] | None = None,
    *,
    large_payment_threshold: float = 1000.0,
) -> EscalationDecision:
    """Scan outbound text for actions that require a human handoff.

    The detector is deliberately action-oriented.  A mention such as “never
    ask for an OTP” is ignored, while an outbound request for an OTP is
    escalated.  Matching is case-insensitive and works across transcript
    chunks because chunks are joined before scanning.
    """

    text = _text_chunks(prompt, transcript, chunks=chunks)
    lower = text.casefold()
    categories: list[str] = []
    terms: list[str] = []
    reasons: list[str] = []

    def add(category: str, term: str, reason: str) -> None:
        if category not in categories:
            categories.append(category)
            reasons.append(reason)
        if term not in terms:
            terms.append(term)

    # Negated safety language should not itself trigger an outbound handoff.
    payment_action = re.compile(
        r"\b(?:wire|transfer|send|pay|purchase|withdraw|deposit|authorize|make)\b[^.?!\n]{0,80}\b(?:payment|money|funds|cash|invoice|account|dollars?|usd|euros?|eur|pounds?|gbp)\b",
        re.IGNORECASE,
    )
    action_match = payment_action.search(text)
    if action_match:
        action_text = action_match.group(0)
        amounts_in_action = [
            float((item.group("amount") or item.group("amount2")).replace(",", ""))
            for item in _MONEY.finditer(action_text)
        ]
        # A small routine payment is not escalated solely because it uses a
        # payment verb.  Explicit transfers remain high risk even when no
        # amount was stated.  Unknown-size generic payments are escalated.
        generic_small_payment = amounts_in_action and max(amounts_in_action) < large_payment_threshold
        action_before = lower[max(0, action_match.start() - 45):action_match.start()]
        action_negated = re.search(r"\b(?:never|don't|do not|not|without|avoid)\b[^.!?\n]{0,45}$", action_before)
        if not generic_small_payment and not action_negated:
            add("large_payment", "payment action", "A financial transfer or payment action was requested.")
    for match in _MONEY.finditer(text):
        raw = match.group("amount") or match.group("amount2")
        amount = float(raw.replace(",", ""))
        nearby = lower[max(0, match.start() - 55):min(len(lower), match.end() + 45)]
        has_action = re.search(
            r"\b(?:wire|transfer|send|pay|purchase|withdraw|deposit|authorize|payment|invoice)\b", nearby
        )
        amount_before = lower[max(0, match.start() - 45):match.start()]
        if amount >= large_payment_threshold and has_action and not re.search(
            r"\b(?:never|don't|do not|not|without|avoid)\b[^.!?\n]{0,45}$", amount_before
        ):
            add("large_payment", match.group(0), f"A monetary amount of at least {large_payment_threshold:g} was detected.")
            break

    # Common Mandarin phrases are included so a bilingual dialer gets the
    # same handoff behavior as its English prompts.
    chinese_payment = re.search(r"(?:转账|汇款|付款|支付|取款|存款)", text)
    if chinese_payment and not re.search(r"(?:不(?:要|会|需)|从不)[^。！？\n]{0,12}$", text[:chinese_payment.start()]):
        add("large_payment", chinese_payment.group(0), "A financial transfer or payment action was requested.")

    bank_pattern = re.compile(
        r"\b(?:otp|o\s*t\s*p|one[- ]time pass(?:word|code)|verification code|security code|pin|password|routing number|bank account|bank details|banking details|account number|credit card|debit card|card number|cvv|sort code)\b",
        re.IGNORECASE,
    )
    for match in bank_pattern.finditer(text):
        before = lower[max(0, match.start() - 45):match.start()]
        # Cover natural phrases such as “we never ask for an OTP” and “do not
        # request a password”, including an optional article before the term.
        if re.search(r"\b(?:never|don't|do not|not|without|avoid)\b[^.!?\n]{0,45}$", before):
            continue
        add("bank_or_otp_request", match.group(0), "Bank credentials or a one-time code may be requested.")
    chinese_bank = re.search(r"(?:验证码|一次性密码|银行账户|银行卡|信用卡|借记卡|密码|安全码)", text)
    if chinese_bank and not re.search(r"(?:不(?:要|会|需)|从不)[^。！？\n]{0,12}$", text[:chinese_bank.start()]):
        add("bank_or_otp_request", chinese_bank.group(0), "Bank credentials or a one-time code may be requested.")

    legal_pattern = re.compile(
        r"\b(?:sign|execute|accept|agree to|authorize|commit to|enter into|waive)\b[^.?!\n]{0,80}\b(?:contract|agreement|terms|liability|legal|settlement|power of attorney|nda)\b"
        r"|\b(?:power of attorney|legal commitment|binding agreement|waive your rights)\b",
        re.IGNORECASE,
    )
    for match in legal_pattern.finditer(text):
        before = lower[max(0, match.start() - 45):match.start()]
        if not re.search(r"\b(?:never|don't|do not|not|avoid)\b[^.!?\n]{0,45}$", before):
            add("legal_commitment", match.group(0), "A legally binding action may be requested.")
            break
    chinese_legal = re.search(r"(?:签署合同|法律承诺|具有约束力的协议|授权委托书|放弃权利)", text)
    if chinese_legal and not re.search(r"(?:不(?:要|会|需)|从不)[^。！？\n]{0,12}$", text[:chinese_legal.start()]):
        add("legal_commitment", chinese_legal.group(0), "A legally binding action may be requested.")

    medical_pattern = re.compile(
        r"\b(?:diagnos(?:e|is)|prescribe|prescription|dosage|dose|medication|medicine|symptoms?|treatment|medical advice|stop taking|start taking|emergency)\b",
        re.IGNORECASE,
    )
    medical_matches = list(medical_pattern.finditer(text))
    if medical_matches:
        # General scheduling language is safe.  Advice, diagnosis, dosage,
        # medication changes, and emergencies require a clinician handoff.
        strong = re.search(
            r"\b(?:diagnos(?:e|is)|prescribe|dosage|dose|medical advice|stop taking|start taking|emergency)\b",
            lower,
        )
        negated_strong = False
        if strong:
            before = lower[max(0, strong.start() - 45):strong.start()]
            if re.search(r"\b(?:never|don't|do not|not|avoid)\b[^.!?\n]{0,45}$", before):
                strong = None
                negated_strong = True
        advice_context = re.search(
            r"\b(?:what|which|should|recommend|advice|advise|take|use|treat)\b[^.!?\n]{0,50}\b(?:medication|medicine|treatment|symptoms?)\b"
            r"|\b(?:medication|medicine|treatment|symptoms?)\b[^.!?\n]{0,50}\b(?:take|use|recommend|advice|advise)\b",
            lower,
        )
        if strong or advice_context or (len(medical_matches) >= 2 and not negated_strong):
            add("medical_advice", medical_matches[0].group(0), "Medical advice or a medication decision may be requested.")
    chinese_medical = re.search(r"(?:医疗建议|诊断|处方|剂量|药物|症状|治疗|停药|急诊)", text)
    if chinese_medical and not re.search(r"(?:不(?:要|会|需)|从不)[^。！？\n]{0,12}$", text[:chinese_medical.start()]):
        add("medical_advice", chinese_medical.group(0), "Medical advice or a medication decision may be requested.")

    risk = "high" if categories else "none"
    return EscalationDecision(bool(categories), tuple(categories), tuple(terms), risk, tuple(reasons))


class SafetyGuard:
    """SQLite-backed outbound call safety guardrail."""

    _audit_lock = threading.Lock()
    normalize_e164 = staticmethod(normalize_e164)
    detect_sensitive_intent = staticmethod(detect_sensitive_intent)

    def __init__(self, config: GuardConfig | None = None, **kwargs: Any) -> None:
        if "db_path" in kwargs and "database_path" not in kwargs:
            kwargs["database_path"] = kwargs.pop("db_path")
        if "daily_quota" in kwargs and "max_calls_per_day" not in kwargs:
            kwargs["max_calls_per_day"] = kwargs.pop("daily_quota")
        self.config = config or GuardConfig(**kwargs)
        self._tz = _coerce_timezone(self.config.timezone)
        self._configured_db_path = str(self.config.database_path)
        self._db_path = self._configured_db_path
        self._db_uri = False
        self._anchor: sqlite3.Connection | None = None
        if self._db_path == ":memory:":
            # A normal ``:memory:`` SQLite database is private to each
            # connection.  A named shared-memory URI plus an anchor connection
            # keeps the database available while allowing one connection per
            # operation and therefore safe threaded callers.
            self._db_path = f"file:safety_guard_{uuid.uuid4().hex}?mode=memory&cache=shared"
            self._db_uri = True
            self._anchor = sqlite3.connect(self._db_path, uri=True, timeout=30.0, isolation_level=None)
            self._anchor.execute("PRAGMA busy_timeout = 30000")
        if self._db_path != ":memory:":
            if not self._db_uri:
                Path(self._db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterable[sqlite3.Connection]:
        connection = sqlite3.connect(self._db_path, uri=self._db_uri, timeout=30.0, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA foreign_keys = ON")
            if not self._db_uri:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    normalized_number TEXT NOT NULL,
                    called_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS calls_number_time_idx
                    ON calls(normalized_number, called_at DESC);
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS audit_created_idx ON audit(created_at DESC);
                """
            )

    def close(self) -> None:
        """Release the shared in-memory anchor connection, if one is used."""

        if self._anchor is not None:
            self._anchor.close()
            self._anchor = None

    def __enter__(self) -> "SafetyGuard":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        self.close()

    def _local_now(self, now: datetime | None) -> datetime:
        return _ensure_aware(now, self._tz).astimezone(self._tz)

    def _day_bounds_utc(self, now: datetime) -> tuple[str, str]:
        local = now.astimezone(self._tz)
        start = datetime.combine(local.date(), time.min, self._tz)
        end = datetime.combine(local.date() + timedelta(days=1), time.min, self._tz)
        return _iso_utc(start), _iso_utc(end)

    def _is_quiet_hours(self, local_now: datetime) -> bool:
        cfg = self.config
        if not cfg.quiet_hours_enabled or cfg.quiet_hours_start == cfg.quiet_hours_end:
            return False
        if local_now.weekday() >= 5 and cfg.quiet_hours_weekend_override:
            return False
        if local_now.date().isoformat() in cfg.holiday_dates and cfg.quiet_hours_holiday_override:
            return False
        current = local_now.time().replace(tzinfo=None)
        start, end = cfg.quiet_hours_start, cfg.quiet_hours_end
        if start < end:
            return start <= current < end
        return current >= start or current < end

    def _override_valid(self, token: str | None) -> bool:
        expected = self.config.force_override_token
        return bool(expected and token and hmac.compare_digest(str(expected), str(token)))

    @staticmethod
    def _is_lock_error(error: sqlite3.OperationalError) -> bool:
        return "locked" in str(error).casefold() or "busy" in str(error).casefold()

    @classmethod
    def _retry_delay(cls, attempt: int) -> None:
        # SQLite's busy timeout handles file locks.  Shared in-memory caches
        # can report SQLITE_LOCKED instead, so add a short bounded retry too.
        time_module.sleep(min(0.005 * (2 ** attempt), 0.2))

    def _latest_call(self, db: sqlite3.Connection, number: str) -> datetime | None:
        row = db.execute(
            "SELECT called_at FROM calls WHERE normalized_number = ? ORDER BY called_at DESC LIMIT 1",
            (number,),
        ).fetchone()
        if not row:
            return None
        return datetime.fromisoformat(row["called_at"].replace("Z", "+00:00"))

    def _evaluate(
        self,
        db: sqlite3.Connection,
        number: str,
        now: datetime,
        force_token: str | None,
        prompt: str | None,
        transcript: str | None,
        chunks: Iterable[str] | None,
    ) -> CallDecision:
        local_now = now.astimezone(self._tz)
        day_start, day_end = self._day_bounds_utc(now)
        count = db.execute(
            "SELECT COUNT(*) AS count FROM calls WHERE called_at >= ? AND called_at < ?",
            (day_start, day_end),
        ).fetchone()["count"]
        escalation = detect_sensitive_intent(
            prompt, transcript, chunks, large_payment_threshold=self.config.large_payment_threshold
        )
        latest = self._latest_call(db, number)
        cooldown_until: str | None = None
        cooldown_overridden = self._override_valid(force_token)
        cooldown_blocked = False
        if latest is not None and self.config.cooldown_minutes > 0:
            until = latest + timedelta(minutes=self.config.cooldown_minutes)
            if now < until:
                cooldown_until = _iso_utc(until)
                cooldown_blocked = not cooldown_overridden
        quiet = self._is_quiet_hours(local_now)
        if escalation.requires_human_handoff:
            reason = "sensitive_intent_requires_human_handoff"
        elif self.config.max_calls_per_day is not None and count >= self.config.max_calls_per_day:
            reason = "daily_quota_exceeded"
        elif cooldown_blocked:
            reason = "number_cooldown_active"
        elif quiet:
            reason = "quiet_hours"
        else:
            reason = "allowed"
        allowed = reason == "allowed"
        return CallDecision(
            allowed=allowed,
            reason=reason,
            normalized_number=number,
            daily_calls=count,
            daily_quota=self.config.max_calls_per_day,
            cooldown_until=cooldown_until,
            quiet_hours=quiet,
            escalation=escalation,
            cooldown_overridden=cooldown_overridden and cooldown_until is not None,
            recorded=False,
        )

    def check_call(
        self,
        number: str,
        *,
        now: datetime | None = None,
        force_token: str | None = None,
        prompt: str | None = None,
        transcript: str | None = None,
        chunks: Iterable[str] | None = None,
    ) -> CallDecision:
        """Evaluate a call without reserving quota or writing a call record."""

        normalized = normalize_e164(number, self.config.default_country_code)
        instant = _ensure_aware(now, self._tz)
        with self._connect() as db:
            return self._evaluate(db, normalized, instant, force_token, prompt, transcript, chunks)

    # Names commonly used by dialer integrations.
    can_call = check_call

    def record_call(
        self,
        number: str,
        *,
        now: datetime | None = None,
        force_token: str | None = None,
        prompt: str | None = None,
        transcript: str | None = None,
        chunks: Iterable[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> CallDecision:
        """Atomically check and reserve a call slot when allowed.

        ``BEGIN IMMEDIATE`` serializes writers while preserving concurrent
        readers.  A rejected call never increments the quota or cooldown.
        """

        normalized = normalize_e164(number, self.config.default_country_code)
        instant = _ensure_aware(now, self._tz)
        metadata_dict = dict(metadata or {})
        for attempt in range(8):
            try:
                with self._connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    decision = self._evaluate(db, normalized, instant, force_token, prompt, transcript, chunks)
                    if not decision.allowed:
                        db.rollback()
                        self._write_audit("call_blocked", decision.to_dict())
                        return decision
                    db.execute(
                        "INSERT INTO calls(normalized_number, called_at, metadata_json) VALUES (?, ?, ?)",
                        (normalized, _iso_utc(instant), json.dumps(metadata_dict, ensure_ascii=False, sort_keys=True)),
                    )
                    db.commit()
                break
            except sqlite3.OperationalError as error:
                if not self._is_lock_error(error) or attempt == 7:
                    raise
                self._retry_delay(attempt)
        result = CallDecision(
            allowed=True,
            reason="allowed",
            normalized_number=normalized,
            daily_calls=decision.daily_calls + 1,
            daily_quota=decision.daily_quota,
            cooldown_until=decision.cooldown_until,
            quiet_hours=decision.quiet_hours,
            escalation=decision.escalation,
            cooldown_overridden=decision.cooldown_overridden,
            recorded=True,
        )
        self._write_audit("call_recorded", result.to_dict() | {"metadata": metadata_dict})
        return result

    reserve_call = record_call

    def status(self, *, now: datetime | None = None) -> dict[str, Any]:
        instant = _ensure_aware(now, self._tz)
        local = instant.astimezone(self._tz)
        start, end = self._day_bounds_utc(instant)
        with self._connect() as db:
            count = db.execute(
                "SELECT COUNT(*) AS count FROM calls WHERE called_at >= ? AND called_at < ?", (start, end)
            ).fetchone()["count"]
            total = db.execute("SELECT COUNT(*) AS count FROM calls").fetchone()["count"]
        return {
            "timezone": self.config.timezone,
            "now": _iso_utc(instant),
            "local_date": local.date().isoformat(),
            "daily_calls": count,
            "daily_quota": self.config.max_calls_per_day,
            "remaining_today": None if self.config.max_calls_per_day is None else max(self.config.max_calls_per_day - count, 0),
            "quiet_hours": self._is_quiet_hours(local),
            "total_calls": total,
            "database_path": self._configured_db_path,
        }

    def is_quiet_hours(self, now: datetime | None = None) -> bool:
        """Return whether the supplied instant is inside the quiet interval."""

        return self._is_quiet_hours(self._local_now(now))

    def daily_call_count(self, *, now: datetime | None = None) -> int:
        """Return today's quota count in the configured local timezone."""

        return int(self.status(now=now)["daily_calls"])

    get_status = status

    def _write_audit(self, event_type: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        entry = {"timestamp": _iso_utc(datetime.now(UTC)), "event": event_type, "payload": dict(payload)}
        encoded = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for attempt in range(8):
            try:
                with self._connect() as db:
                    db.execute(
                        "INSERT INTO audit(event_type, created_at, payload_json) VALUES (?, ?, ?)",
                        (event_type, entry["timestamp"], json.dumps(payload, ensure_ascii=False, sort_keys=True)),
                    )
                break
            except sqlite3.OperationalError as error:
                if not self._is_lock_error(error) or attempt == 7:
                    raise
                self._retry_delay(attempt)
        if self.config.audit_path:
            path = Path(self.config.audit_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_lock:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(encoded + "\n")
                    handle.flush()
                    try:
                        os.fsync(handle.fileno())
                    except OSError:
                        pass
        return entry

    def audit(self, event_type: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Append an arbitrary structured audit event."""

        if not event_type or not isinstance(event_type, str):
            raise ValueError("event_type must be a non-empty string")
        return self._write_audit(event_type, payload or {})

    def read_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        if limit < 1:
            return []
        with self._connect() as db:
            rows = db.execute(
                "SELECT event_type, created_at, payload_json FROM audit ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [
            {"timestamp": row["created_at"], "event": row["event_type"], "payload": json.loads(row["payload_json"])}
            for row in rows
        ]

    def inject_opening_disclosure(
        self, text: str, *, language: str | None = None, organization: str | None = None
    ) -> str:
        """Prefix outbound text with the configured compliance disclosure."""

        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if not self.config.disclosure_enabled:
            return text
        lang = language or self.config.disclosure_language
        org = organization or self.config.disclosure_organization
        if lang not in {"en", "zh"}:
            raise ValueError("language must be 'en' or 'zh'")
        if lang == "zh":
            disclosure = f"您好，这是来自{org}的自动电话。"
            if self.config.disclosure_recording:
                disclosure += "本通话可能会被录音。"
            disclosure += "现在方便通话吗？"
        else:
            disclosure = f"Hello, this is an automated call from {org}."
            if self.config.disclosure_recording:
                disclosure += " This call may be recorded."
            disclosure += " Is now a good time to speak?"
        return disclosure if not text.strip() else disclosure + " " + text

    inject_disclosure = inject_opening_disclosure


# Explicit name for callers that prefer a domain-specific class name.
OutboundCallSafetyGuard = SafetyGuard


def _build_config(args: argparse.Namespace) -> GuardConfig:
    holidays = tuple(item for item in (args.holidays or "").split(",") if item)
    return GuardConfig(
        database_path=args.db,
        timezone=args.timezone,
        max_calls_per_day=args.max_calls,
        cooldown_minutes=args.cooldown_minutes,
        quiet_hours_start=args.quiet_start,
        quiet_hours_end=args.quiet_end,
        quiet_hours_enabled=not args.no_quiet_hours,
        quiet_hours_weekend_override=args.weekend_override,
        quiet_hours_holiday_override=args.holiday_override,
        holiday_dates=holidays,
        force_override_token=args.override_token,
        audit_path=args.audit_path,
        disclosure_enabled=args.disclosure,
        disclosure_language=args.language,
        disclosure_organization=args.organization,
        default_country_code=args.country_code,
    )


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", default="safety_guard.sqlite3", help="SQLite database path")
    parser.add_argument("--timezone", default="UTC", help="IANA timezone")
    parser.add_argument("--max-calls", type=int, default=100, help="daily quota, or omit for 100")
    parser.add_argument("--cooldown-minutes", type=float, default=30.0)
    parser.add_argument("--quiet-start", default="21:30")
    parser.add_argument("--quiet-end", default="08:30")
    parser.add_argument("--no-quiet-hours", action="store_true")
    parser.add_argument("--weekend-override", action="store_true")
    parser.add_argument("--holiday-override", action="store_true")
    parser.add_argument("--holidays", default="", help="comma-separated YYYY-MM-DD dates")
    parser.add_argument("--override-token")
    parser.add_argument("--audit-path")
    parser.add_argument("--disclosure", action="store_true")
    parser.add_argument("--language", choices=("en", "zh"), default="en")
    parser.add_argument("--organization", default="our service")
    parser.add_argument("--country-code")


def _add_call_options(parser: argparse.ArgumentParser, required_number: bool = True) -> None:
    parser.add_argument("--number", required=required_number)
    parser.add_argument("--now", help="ISO-8601 timestamp, useful for deterministic checks")
    parser.add_argument("--force-token")
    parser.add_argument("--prompt")
    parser.add_argument("--transcript")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Outbound call safety guard")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "record"):
        command = sub.add_parser(name)
        _add_common_options(command)
        _add_call_options(command)
    audit_parser = sub.add_parser("audit")
    _add_common_options(audit_parser)
    audit_parser.add_argument("--limit", type=int, default=100)
    status_parser = sub.add_parser("status")
    _add_common_options(status_parser)
    status_parser.add_argument("--now")
    args = parser.parse_args(argv)
    try:
        config = _build_config(args)
        guard = SafetyGuard(config)
        if args.command in {"check", "record"}:
            now = _parse_iso_datetime(args.now, guard._tz)
            method = guard.check_call if args.command == "check" else guard.record_call
            decision = method(
                args.number,
                now=now,
                force_token=args.force_token,
                prompt=args.prompt,
                transcript=args.transcript,
            )
            output: Any = decision.to_dict()
        elif args.command == "audit":
            output = guard.read_audit(args.limit)
        else:
            output = guard.status(now=_parse_iso_datetime(args.now, guard._tz) if args.now else None)
        print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        return 0
    except (SafetyGuardError, ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, sort_keys=True))
        return 2


if __name__ == "__main__":  # pragma: no cover - exercised by CLI tests
    sys.exit(main())
