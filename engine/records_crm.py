"""Offline call recording scanner, searchable CRM, and JSON bridge for CallPilot."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import unicodedata
import uuid
import wave

try:
    from postcall_analyzer import analyze
except ImportError:
    analyze = None


BARS = 32
AUDIO_FIELDS = ("frame_count", "duration_seconds", "sample_rate", "channels", "sample_width", "waveform")
BADGES = {
    "confirmed": "已确认",
    "rescheduled": "已改期",
    "declined": "已拒绝",
    "callback_needed": "待回电",
    "unresolved": "待确认",
}
ZONES = {"UTC": timezone.utc, "Asia/Shanghai": timezone(timedelta(hours=8))}
DEFAULT_DB = Path.home() / "Library/Application Support/CallPilot/records_crm.sqlite3"


# Audio ---------------------------------------------------------------------

def _energy(data: bytes, width: int) -> int:
    # wave returns PCM in native byte order. 8-bit WAV is unsigned.
    if width == 1:
        return sum((v - 128) ** 2 for v in data)
    if width == 3:
        if sys.byteorder == "little":
            return sum((lo + (hi << 16)) ** 2 for lo, hi in struct.iter_unpack("<Hb", data))
        return sum((lo + (hi << 16)) ** 2 for hi, lo in struct.iter_unpack(">bH", data))
    return sum(v * v for v in memoryview(data).cast("h" if width == 2 else "i"))


def read_wav(path: str | Path) -> dict:
    """Read PCM once in bounded chunks. Preserve frame counts and channel energy."""
    with wave.open(str(path), "rb") as source:
        frames = source.getnframes()
        rate = source.getframerate()
        channels = source.getnchannels()
        width = source.getsampwidth()
        if rate <= 0 or channels <= 0 or width not in (1, 2, 3, 4) or source.getcomptype() != "NONE":
            raise ValueError("invalid or unsupported PCM format")
        frame_bytes = channels * width
        chunk_frames = max(1, 65536 // frame_bytes)
        bins = min(BARS, frames)
        rms = []
        for i in range(bins):
            count = (i + 1) * frames // bins - i * frames // bins
            remaining = count
            energy = 0
            while remaining:
                n = min(remaining, chunk_frames)
                data = source.readframes(n)
                if len(data) != n * frame_bytes:
                    raise ValueError("truncated WAV data")
                energy += _energy(data, width)
                remaining -= n
            rms.append(math.sqrt(energy / (count * channels)))
        if source.readframes(1):
            raise ValueError("partial WAV frame")
    peak = max(rms, default=0)
    bars = [rms[i * bins // BARS] / peak for i in range(BARS)] if peak else [0.0] * BARS
    return {
        "frame_count": frames, "duration_seconds": frames / rate,
        "sample_rate": rate, "channels": channels, "sample_width": width,
        "waveform": bars,
    }


# Discovery and sidecars ----------------------------------------------------

@dataclass(frozen=True)
class Recording:
    wav: Path
    transcript: Path | None
    metadata: Path | None

    @property
    def id(self) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, self.wav.as_uri()))

    def signature(self) -> str:
        # Changes to the selected sidecar (including deletion) invalidate the card.
        files = {"version": 1, "analyzer": analyze is not None}
        for key, path in (("wav", self.wav), ("transcript", self.transcript), ("metadata", self.metadata)):
            if path:
                info = path.stat()
                files[key] = [path.name, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        return json.dumps(files)


def _walk_error(exc: OSError) -> None:
    raise exc  # Never prune a root after a partial directory traversal.


def scan_recordings(root: str | Path):
    """Yield one source per WAV, including WAVs directly under the root."""
    root = Path(root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    for folder, subdirs, names in os.walk(root, onerror=_walk_error):
        subdirs.sort()
        paths = [Path(folder) / name for name in sorted(names)
                 if name.lower().endswith((".wav", ".txt", ".jsonl")) or name.lower() == "metadata.json"]
        files = [p for p in paths if not p.is_symlink() and p.is_file()]
        wavs = [p for p in files if p.suffix.lower() == ".wav"]
        if not wavs:
            continue
        by_name = {p.name.casefold(): p for p in files}
        sidecars = [p for p in files if p.suffix.lower() in (".jsonl", ".txt")]
        for wav in wavs:
            transcript = next((
                by_name[stem + ext]
                for stem in (wav.stem.casefold(), "transcript")
                for ext in (".jsonl", ".txt") if stem + ext in by_name
            ), None)
            if not transcript and len(wavs) == len(sidecars) == 1:
                transcript = sidecars[0]
            yield Recording(wav, transcript, by_name.get("metadata.json"))


def _string(value) -> str:
    if not isinstance(value, str):
        return ""
    return value.encode("utf-8", "replace").decode("utf-8").replace("\x00", "").strip()


def _metadata(path: Path | None, warnings: list[str]) -> dict:
    if path:
        try:
            obj = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(obj, dict):
                return obj
        except (UnicodeError, ValueError, RecursionError):
            pass
        warnings.append("Invalid metadata.json ignored")
    return {}


def _timestamp(value, zone: timezone) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value >= 1e11:
                value /= 1000
            if value >= 1e9:  # Exclude elapsed offsets in JSONL.
                return datetime.fromtimestamp(value, zone)
        if isinstance(value, str):
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return dt.astimezone(zone) if dt.tzinfo else dt.replace(tzinfo=zone)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _transcript(path: Path | None, zone: timezone, warnings: list[str]) -> tuple[str, datetime | None]:
    if not path:
        return "", None
    text = path.read_text(encoding="utf-8-sig", errors="replace").replace("\x00", "").strip()
    if path.suffix.lower() == ".txt":
        return text, None
    turns = []
    first_stamp = None
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            obj = None
        if isinstance(obj, dict):
            body = _string(obj.get("text") or obj.get("content"))
            if body:
                speaker = _string(obj.get("speaker") or obj.get("role"))
                turns.append(f"{speaker}: {body}" if speaker else body)
                first_stamp = first_stamp or _timestamp(obj.get("timestamp"), zone)
                continue
        skipped += 1
    if skipped:
        warnings.append(f"Skipped {skipped} invalid JSONL line(s)")
    return "\n".join(turns), first_stamp


# Post-call enrichment ------------------------------------------------------

_CODE = r"\s*(?:number|no\.?|id|编号|号)?[\s:#-]*([A-Z0-9]+(?:[-_][A-Z0-9]+)*)"
_REFERENCE = re.compile(r"(?:\b(?:order|ticket|tracking)\b|订单|工单|快递|运单|单号)" + _CODE, re.I)
_GENERIC_REF = re.compile(r"(?:\b(?:reference|ref)\b|参考号|参考编号)" + _CODE, re.I)
_NUMBER = r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?"
_MONEY = re.compile(
    rf"(USD|CNY|RMB|人民币|¥|\$)\s*({_NUMBER})|({_NUMBER})\s*(美元|元|USD|CNY|yuan|dollars?)", re.I
)
_SLOT = re.compile(
    r"(\d{4}-\d{2}-\d{2}|tomorrow|明天|today|今天)"
    r"(?:(?:T|\s*(?:at\s*|上午|下午|晚上)?)(\d{1,2})"
    r"(?::(\d{2})(?::(\d{2}))?|点(?:(\d{1,2})分?)?|(?=\s*(?:am|pm)))"
    r"\s*(am|pm|Z|[+-]\d{2}:\d{2})?)?", re.I
)


def _fallback_slot(text: str, now: datetime) -> str | None:
    for clause in re.split(r"[\n。!?！？]", text):
        if not re.search(r"appoint|book|reschedul|meeting|confirmed|预约|约在|改期|会议", clause, re.I):
            continue
        match = _SLOT.search(clause)
        if not match:
            continue
        day, hour, minute, second, zh_minute, suffix = match.groups()
        try:
            if day.lower() in ("tomorrow", "明天", "today", "今天"):
                day = (now.date() + timedelta(days=int(day.lower() in ("tomorrow", "明天")))).isoformat()
            if hour is None:
                return date.fromisoformat(day).isoformat()
            hour = int(hour)
            minutes = int(minute or zh_minute or 0)
            suffix = (suffix or "").upper()
            if suffix in ("AM", "PM"):
                if not 1 <= hour <= 12:
                    continue
                hour = hour % 12 + (12 if suffix == "PM" else 0)
                suffix = ""
            elif ("下午" in match[0] or "晚上" in match[0]) and hour < 12:
                hour += 12
            start = _timestamp(f"{day}T{hour:02}:{minutes:02}:{second or '00'}{suffix}", now.tzinfo)
            return start.isoformat() if start else None
        except (ValueError, OverflowError):
            continue
    return None


def _fallback(text: str, now: datetime) -> dict:
    text = unicodedata.normalize("NFKC", text)
    outcome = "unresolved"
    for key, pattern in (
        ("declined", r"declined?|cancel(?:led|ed)?|no thanks|拒绝|取消|不需要"),
        ("rescheduled", r"reschedul|postpone|改期|改约|改到"),
        ("callback_needed", r"call (?:me )?back|callback|回电|回拨"),
        ("unresolved", r"not confirmed|unconfirmed|未确认|待确认"),
        ("confirmed", r"confirmed|booked|scheduled|确认|预订成功"),
    ):
        if re.search(pattern, text, re.I):
            outcome = key
            break
    refs = [{"id": code} for code in _REFERENCE.findall(text) if any(c.isdigit() for c in code)]
    amounts = []
    for prefix, a, b, suffix in _MONEY.findall(text):
        unit = (prefix or suffix).lower()
        currency = "CNY" if unit in ("cny", "rmb", "人民币", "¥", "元", "yuan") else "USD"
        amount = {"currency": currency, "amount": format(Decimal((a or b).replace(",", "")), ".2f")}
        if amount not in amounts:
            amounts.append(amount)
    return {"outcome": outcome, "appointment": {"start": _fallback_slot(text, now)},
            "references": refs, "amounts": amounts}


def _strings(values) -> list[str]:
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(s for value in values if (s := _string(value))))


def _enrich(text: str, meta: dict, started: datetime, zone: str, uid: str, warnings: list[str]) -> dict:
    recap = None
    if analyze is not None:
        try:
            recap = analyze(text, now=started, timezone=zone, format="text", call_id=uid)
        except Exception:  # An optional analyzer must not take down the whole library.
            warnings.append("Analyzer failed, used offline fallback")
    if recap is None:
        recap = _fallback(text, started)
    outcome = recap["outcome"]
    badge = BADGES[outcome]
    slot = (recap.get("appointment") or {}).get("start")
    refs = [item["id"] for item in recap["references"]]
    # The optional analyzer classifies orders, tickets and tracking numbers only.
    refs.extend(code for code in _GENERIC_REF.findall(unicodedata.normalize("NFKC", text))
                if any(c.isdigit() for c in code))
    refs = _strings(refs + _strings(meta.get("reference_ids")))
    summary = _string(meta.get("summary"))
    if not summary:
        # Prefer a follow-up or booking over a greeting at the start of a long call.
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        highlights = (line for line in lines if re.search(
            r"预约|改期|取消|回电|回拨|订单|退款|appointment|book|reschedul|cancel|call back|order|refund",
            line, re.I))
        excerpt = next(highlights, lines[0] if lines else "")
        summary = f"{badge} · {excerpt}" if excerpt else badge
    summary = " ".join(summary.split())
    if len(summary) > 160:
        summary = summary[:159] + "…"
    return {
        "outcome": outcome, "outcome_badge": badge, "summary": summary,
        "appointment_at": None if outcome == "declined" else slot,
        "reference_ids": refs, "amounts": recap["amounts"],
    }


def read_record(source: Recording, *, cached_audio: dict | None = None) -> dict:
    audio = cached_audio if cached_audio is not None else read_wav(source.wav)
    warnings = []
    meta = _metadata(source.metadata, warnings)
    zone_name = _string(meta.get("timezone")) or "Asia/Shanghai"
    if zone_name not in ZONES:
        warnings.append("Unsupported timezone, using Asia/Shanghai")
        zone_name = "Asia/Shanghai"
    zone = ZONES[zone_name]
    text, stamp = _transcript(source.transcript, zone, warnings)
    started = next((dt for key in ("started_at", "timestamp", "start_time", "created_at")
                    if (dt := _timestamp(meta.get(key), zone))), None)
    started = started or stamp or datetime.fromtimestamp(source.wav.stat().st_mtime, zone)
    uid = source.id
    return {
        "id": uid, "call_id": _string(meta.get("call_id") or meta.get("id")) or uid,
        "wav_path": str(source.wav), "started_at": started.isoformat(),
        "phone": _string(meta.get("phone") or meta.get("phone_number")),
        "contact_name": _string(meta.get("contact_name") or meta.get("name")),
        "tags": _strings(meta.get("tags")), "warnings": warnings,
        **audio, **_enrich(text, meta, started, zone_name, uid, warnings),
        "transcript": text,
    }


# Search --------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    rowid INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    root TEXT NOT NULL,
    signature TEXT NOT NULL,
    started REAL NOT NULL,
    day TEXT NOT NULL,
    outcome TEXT NOT NULL,
    card TEXT NOT NULL,
    transcript TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    indexed_at TEXT
);
CREATE INDEX IF NOT EXISTS by_root ON recordings(root);
CREATE INDEX IF NOT EXISTS by_time ON recordings(started DESC, id);
CREATE INDEX IF NOT EXISTS by_day ON recordings(day);
CREATE TABLE IF NOT EXISTS recording_tags (
    tag TEXT NOT NULL,
    recording INTEGER NOT NULL REFERENCES recordings(rowid) ON DELETE CASCADE,
    PRIMARY KEY(tag, recording)
);
CREATE INDEX IF NOT EXISTS by_recording ON recording_tags(recording);
CREATE VIRTUAL TABLE IF NOT EXISTS recording_fts USING fts5(
    summary, transcript, phone, reference_ids, contact_name, tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS remove_search AFTER DELETE ON recordings BEGIN
    DELETE FROM recording_fts WHERE rowid = old.rowid;
END;
"""

_HAN = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af])")


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _tokens(text: str) -> str:
    # unicode61 otherwise treats a whole Chinese sentence as one token.
    return _HAN.sub(r" \1 ", _fold(text))


def _match(query: str) -> str:
    # Only application-generated syntax reaches MATCH. A Han run is one phrase.
    terms = []
    for word in re.findall(r"[^\W_]+", _fold(query)):
        value = _tokens(word).strip()
        terms.append(f'"{value}"' + ("" if _HAN.fullmatch(word[-1]) else "*"))
    if not terms:
        raise ValueError("search requires a letter or digit")
    return " AND ".join(terms)


def _search_fields(card: dict, transcript: str) -> tuple[str, ...]:
    digits = re.sub(r"\D", "", _fold(card["phone"]))
    # Additional suffix tokens let partial phone queries use the prefix index.
    phone = " ".join([card["phone"]] + [digits[i:] for i in range(min(32, len(digits)))])
    refs = " ".join(card["reference_ids"] + [re.sub(r"[\W_]", "", code)
                                            for code in card["reference_ids"]])
    return tuple(_tokens(s) for s in (card["summary"], transcript, phone, refs, card["contact_name"]))


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class RecordsCRM:
    """A single local SQLite library. Open with 'with RecordsCRM(path) as crm:'."""

    def __init__(self, db: str | Path = DEFAULT_DB):
        if str(db) != ":memory:":
            db = Path(db).expanduser()
            db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(db, timeout=10)
        try:
            self.db.execute("PRAGMA foreign_keys = ON")
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.executescript(_SCHEMA)
            self._ensure_stats_columns()
            # Cover the entire stats query without loading cards or transcripts.
            self.db.execute("CREATE INDEX IF NOT EXISTS by_outcome "
                            "ON recordings(outcome, duration_seconds, indexed_at)")
        except Exception:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def _ensure_stats_columns(self) -> None:
        """Backfill older libraries from cached cards. Historical index times are unknown."""
        def upgraded():
            return any(row[1] == "indexed_at" for row in self.db.execute("PRAGMA table_info(recordings)"))

        if upgraded():
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if upgraded():  # Another CLI process may have completed the upgrade.
                return
            self.db.execute("ALTER TABLE recordings ADD COLUMN duration_seconds REAL NOT NULL DEFAULT 0")
            self.db.execute("ALTER TABLE recordings ADD COLUMN indexed_at TEXT")
            durations = [(json.loads(card)["duration_seconds"], rowid)
                         for rowid, card in self.db.execute("SELECT rowid, card FROM recordings")]
            self.db.executemany("UPDATE recordings SET duration_seconds=? WHERE rowid=?", durations)
            self.db.execute("DROP INDEX IF EXISTS by_outcome")

    def _cached_audio(self, uid: str, old: str, new: str) -> dict | None:
        previous, current = json.loads(old), json.loads(new)
        if previous["version"] != current["version"] or previous["wav"] != current["wav"]:
            return None
        row = self.db.execute("SELECT card FROM recordings WHERE id=?", (uid,)).fetchone()
        card = json.loads(row[0])
        return {key: card[key] for key in AUDIO_FIELDS}

    def _insert(self, root: str, signature: str, record: dict) -> None:
        card = record.copy()
        text = card.pop("transcript")
        started = datetime.fromisoformat(card["started_at"])
        rowid = self.db.execute(
            """INSERT INTO recordings(id, root, signature, started, day, outcome, card, transcript,
                                      duration_seconds, indexed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (card["id"], root, signature, started.timestamp(), started.date().isoformat(),
             card["outcome"], _json(card), text, card["duration_seconds"],
             datetime.now(timezone.utc).isoformat(timespec="microseconds")),
        ).lastrowid
        self.db.executemany("INSERT INTO recording_tags(tag, recording) VALUES (?, ?)",
                            [(tag, rowid) for tag in dict.fromkeys(map(_fold, card["tags"]))])
        self.db.execute(
            "INSERT INTO recording_fts(rowid, summary, transcript, phone, reference_ids, contact_name)"
            " VALUES (?, ?, ?, ?, ?, ?)", (rowid, *_search_fields(card, text))
        )

    def index(self, root: str | Path, *, force: bool = False) -> dict:
        """Refresh a directory atomically. A missing/unreadable root never purges the index."""
        root = str(Path(root).expanduser().resolve(strict=True))
        stats = dict(discovered=0, added=0, updated=0, skipped=0, removed=0, errors=[])
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            stale = dict(self.db.execute("SELECT id, signature FROM recordings WHERE root=?", (root,)))
            for source in scan_recordings(root):
                stats["discovered"] += 1
                uid = source.id
                old = stale.get(uid)
                try:
                    signature = source.signature()
                    if not force and old == signature:
                        stats["skipped"] += 1
                        del stale[uid]
                        continue
                    cached = self._cached_audio(uid, old, signature) if old and not force else None
                    record = read_record(source, cached_audio=cached)
                    if source.signature() != signature:
                        raise OSError("recording changed during scan")
                except OSError as exc:
                    # A temporary read failure or an active writer can be retried next scan.
                    stale.pop(uid, None)
                    stats["errors"].append({"path": str(source.wav), "error": str(exc) or type(exc).__name__})
                    continue
                except (EOFError, ValueError, OverflowError, RuntimeError, struct.error, wave.Error) as exc:
                    stats["errors"].append({"path": str(source.wav), "error": str(exc) or type(exc).__name__})
                    continue
                # Also handle an overlapping root that previously owned this WAV.
                replaced = self.db.execute("DELETE FROM recordings WHERE id=?", (uid,)).rowcount
                self._insert(root, signature, record)
                stats["updated" if replaced else "added"] += 1
                stale.pop(uid, None)
            self.db.executemany("DELETE FROM recordings WHERE id=?", [(uid,) for uid in stale])
            stats["removed"] = len(stale)
        return stats

    def stats(self) -> dict:
        """Summarize all current recordings using one consistent SQLite snapshot."""
        groups = self.db.execute(
            """SELECT outcome, count(*), sum(duration_seconds), max(indexed_at)
               FROM recordings GROUP BY outcome"""
        ).fetchall()
        counts = {outcome: count for outcome, count, _, _ in groups}
        return {
            "total_recordings": sum(counts.values()),
            "total_duration_seconds": math.fsum(duration for _, _, duration, _ in groups),
            "outcome_counts": counts,
            "latest_indexed_at": max((stamp for _, _, _, stamp in groups if stamp), default=None),
        }

    def detail(self, uid: str) -> dict:
        row = self.db.execute("SELECT card, transcript FROM recordings WHERE id=?", (uid,)).fetchone()
        if row is None:
            raise ValueError("record not found")
        return {**json.loads(row[0]), "transcript": row[1]}

    def search(self, query: str | None = None, *, tag: str | None = None,
               outcome: str | None = None, date_from: str | None = None,
               date_to: str | None = None, limit: int = 50, offset: int = 0) -> dict:
        """Return paged cards newest first, with inclusive local calendar-day filters."""
        if not 1 <= limit <= 500 or not 0 <= offset < 2**63:
            raise ValueError("limit must be 1..500 and offset a non-negative Int64")
        if outcome is not None and outcome not in BADGES:
            raise ValueError("unknown outcome")
        for day in (date_from, date_to):
            if day is not None and date.fromisoformat(day).isoformat() != day:
                raise ValueError("expected YYYY-MM-DD")
        if date_from and date_to and date_from > date_to:
            raise ValueError("reversed date range")
        source = " FROM recordings r"
        where, params = [], []
        if query is not None:
            source += " JOIN recording_fts ON recording_fts.rowid = r.rowid"
            where.append("recording_fts MATCH ?")
            params.append(_match(query))
        if tag is not None:
            source += " JOIN recording_tags t ON t.recording = r.rowid"
            where.append("t.tag = ?")
            params.append(_fold(tag.strip()))
        for clause, value in (("r.outcome = ?", outcome), ("r.day >= ?", date_from), ("r.day <= ?", date_to)):
            if value is not None:
                where.append(clause)
                params.append(value)
        if where:
            source += " WHERE " + " AND ".join(where)
        with self.db:
            self.db.execute("BEGIN")
            total = self.db.execute("SELECT count(*)" + source, params).fetchone()[0]
            rows = self.db.execute("SELECT r.card" + source + " ORDER BY r.started DESC, r.id LIMIT ? OFFSET ?",
                                   [*params, limit, offset])
            return {"records": [json.loads(row[0]) for row in rows], "total": total,
                    "limit": limit, "offset": offset}


# Exporters -----------------------------------------------------------------

def _markdown(value: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()<>#|~])", r"\\\1", " ".join(value.split()))


def render_markdown(record: dict) -> str:
    """Compact recap. Deliberately omit the raw transcript and local paths."""
    fields = [
        ("Call", record["call_id"]),
        ("Started", record["started_at"]),
        ("Contact", record["contact_name"]),
        ("Phone", record["phone"]),
        ("Duration", f'{record["duration_seconds"]:.3f} s'),
        ("Outcome", f'{record["outcome_badge"]} ({record["outcome"]})'),
        ("Appointment", record["appointment_at"]),
        ("References", ", ".join(record["reference_ids"])),
        ("Amounts", ", ".join(f'{a["currency"]} {a["amount"]}' for a in record["amounts"])),
        ("Tags", ", ".join(record["tags"])),
    ]
    lines = ["# Call recap", "", _markdown(record["summary"]), ""]
    lines.extend(f"- **{label}** {_markdown(value)}" for label, value in fields if value)
    return "\n".join(lines) + "\n"


def webhook_payload(record: dict, platform: str) -> dict:
    text = render_markdown(record)
    limit = 4000 if platform == "feishu" else 4096
    if len(text.encode()) > limit:
        text = text.encode()[:limit - 3].decode("utf-8", "ignore") + "…"
    if platform == "feishu":
        return {"msg_type": "interactive", "card": {"elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": text}}
        ]}}
    if platform == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": text}}
    raise ValueError("unknown webhook platform")


def _ics_text(value: str) -> str:
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return re.sub(r"\r\n?|\n", r"\\n", value)


def _fold_line(line: str) -> str:
    parts = []
    length = 0
    for char in line:
        size = len(char.encode())
        if length + size > 75:
            parts.append("\r\n ")
            length = 1
        parts.append(char)
        length += size
    return "".join(parts)


def _utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("timed calendar values require a UTC offset")
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def generate_ics(record: dict, duration: int = 30) -> str:
    """RFC 5545 VEVENT with a stable UID and either UTC times or exclusive dates."""
    slot = record["appointment_at"]
    if not slot or record["outcome"] == "declined":
        raise ValueError("no resolved appointment")
    if duration <= 0:
        raise ValueError("duration must be positive")
    if len(slot) == 10:
        day = date.fromisoformat(slot)
        times = [f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
                 f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}"]
    else:
        start = datetime.fromisoformat(slot.replace("Z", "+00:00"))
        times = ["DTSTART:" + _utc(start), "DTEND:" + _utc(start + timedelta(minutes=duration))]
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//CallPilot//Records CRM//EN",
        "BEGIN:VEVENT", "UID:" + _ics_text(record["id"]) + "@callpilot.local",
        "DTSTAMP:" + _utc(datetime.fromisoformat(record["started_at"])), *times,
        "SUMMARY:" + _ics_text(record["summary"]),
        "DESCRIPTION:" + _ics_text(render_markdown(record)),
        "END:VEVENT", "END:VCALENDAR",
    ]
    return "".join(_fold_line(line) + "\r\n" for line in lines)


def export_record(record: dict, format: str) -> str | dict:
    if format == "markdown":
        return render_markdown(record)
    if format == "ics":
        return generate_ics(record)
    return webhook_payload(record, format)


# JSON command line ---------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB, help="SQLite library path")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("index", "stats", "list", "search", "detail", "export"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--db", default=argparse.SUPPRESS, help="SQLite library path")
        if name == "index":
            cmd.add_argument("root")
            cmd.add_argument("--force", action="store_true", help="re-analyze unchanged recordings")
        if name in ("list", "search"):
            if name == "search":
                cmd.add_argument("query")
            cmd.add_argument("--tag")
            cmd.add_argument("--outcome", choices=BADGES)
            cmd.add_argument("--from", "--date-from", dest="date_from", metavar="YYYY-MM-DD")
            cmd.add_argument("--to", "--date-to", dest="date_to", metavar="YYYY-MM-DD")
            cmd.add_argument("--limit", type=int, default=50)
            cmd.add_argument("--offset", type=int, default=0)
        if name in ("detail", "export"):
            cmd.add_argument("id")
        if name == "export":
            cmd.add_argument("--format", choices=("markdown", "ics", "feishu", "wecom"), required=True)
            cmd.add_argument("--output", type=Path, help="also write the payload to a new file")
    return parser


def _run(args: argparse.Namespace) -> dict:
    with RecordsCRM(args.db) as crm:
        if args.command == "index":
            return crm.index(args.root, force=args.force)
        if args.command == "stats":
            return crm.stats()
        if args.command in ("list", "search"):
            return crm.search(getattr(args, "query", None), tag=args.tag, outcome=args.outcome,
                              date_from=args.date_from, date_to=args.date_to,
                              limit=args.limit, offset=args.offset)
        record = crm.detail(args.id)
    if args.command == "detail":
        return {"record": record}
    content = export_record(record, args.format)
    if args.output:
        data = content if isinstance(content, str) else _json(content)
        with args.output.open("xb") as output:
            output.write(data.encode("utf-8"))
    return {"id": args.id, "format": args.format, "content": content}


def main(argv: list[str] | None = None) -> int:
    command = None
    try:
        args = _parser().parse_args(argv)
        command = args.command
        result = _json({"ok": True, "command": command, **_run(args)})
        code = 0
    except (ValueError, OSError, OverflowError, sqlite3.Error) as exc:
        result = _json({"ok": False, "command": command, "error": str(exc) or type(exc).__name__})
        code = 2
    print(result)
    return code


if __name__ == "__main__":
    sys.exit(main())
