"""Offline English/Chinese post-call analysis and calendar/message exports."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone as tz
from decimal import Decimal
from pathlib import Path
from typing import Any

# Fixed offsets make modern calls reproducible even on machines without tzdata.
_ZONES = {"UTC": tz.utc, "Asia/Shanghai": tz(timedelta(hours=8), "Asia/Shanghai")}
_SPEAKERS = {
    "assistant": ("assistant", "agent", "ai", "客服", "助手", "坐席", "智能助手"),
    "caller": ("caller", "customer", "user", "来电人", "来电者", "用户", "客户"),
}
_ROLES = {label: role for role, labels in _SPEAKERS.items() for label in labels}
_LABEL = re.compile(r"(" + "|".join(_ROLES) + r")\s*[:：]\s*", re.I)
_STAMP = re.compile(r"\[([^\]]+)\]\s*")
_PLAIN_STAMP = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?))\s+"
    r"(?=(?:caller|assistant|agent|客户|客服|来电人|助手)\b)", re.I,
)


@dataclass(frozen=True)
class Turn:
    speaker: str
    text: str
    timestamp: str | int | float | None = None


def parse_transcript(transcript: str, format: str = "auto", *, strict: bool = False) -> list[Turn]:
    """Read one plain utterance or one JSON object per nonblank line."""
    if format not in ("auto", "text", "jsonl"):
        raise ValueError("format must be auto, text or jsonl")
    transcript = transcript.lstrip("\ufeff")
    if format == "auto":
        format = "jsonl" if transcript.lstrip().startswith("{") else "text"
    turns = []
    for number, line in enumerate(transcript.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if format == "jsonl":
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                if strict:
                    raise ValueError(f"line {number}: invalid JSON ({exc.msg})") from exc
                continue
            try:
                if not isinstance(obj, dict):
                    raise ValueError("expected a JSON object")
                speaker = obj.get("speaker", obj.get("role"))
                text = obj.get("text", obj.get("content"))
                stamp = obj.get("timestamp")
                if not isinstance(speaker, str) or speaker.strip().lower() not in _ROLES:
                    raise ValueError("expected caller or assistant speaker")
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("expected nonempty text")
                if stamp is not None and type(stamp) not in (str, int, float):
                    raise ValueError("invalid timestamp")
            except ValueError as exc:
                if strict:
                    raise ValueError(f"line {number}: {exc}") from exc
                continue
            turns.append(Turn(_ROLES[speaker.strip().lower()], text.strip(), stamp))
        else:
            stamp_match = _STAMP.match(line)
            stamp = stamp_match[1] if stamp_match else None
            if stamp_match:
                line = line[stamp_match.end():].strip()
            else:
                plain_stamp = _PLAIN_STAMP.match(line)
                if plain_stamp:
                    stamp = plain_stamp["stamp"]
                    line = line[plain_stamp.end():].strip()
            label = _LABEL.match(line)
            speaker = _ROLES[label[1].lower()] if label else "unknown"
            text = line[label.end():].strip() if label else line
            if text:
                turns.append(Turn(speaker, text, stamp))
    return turns


def _local(value: str | datetime, zone: tz) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value.replace(tzinfo=zone)
    return value.astimezone(zone)


def _anchor(stamp: str | int | float | None, zone: tz) -> datetime | None:
    if isinstance(stamp, str):
        if re.fullmatch(r"\d{10,13}", stamp):
            stamp = int(stamp)
        elif re.match(r"^\d{4}-\d{2}-\d{2}", stamp):
            return _local(stamp, zone)
    # Small numeric timestamps are elapsed call time, not a date in 1970.
    if isinstance(stamp, (int, float)) and stamp >= 1_000_000_000:
        seconds = stamp / 1000 if stamp >= 1_000_000_000_000 else stamp
        return datetime.fromtimestamp(seconds, zone)
    return None


# Dates and clocks are parsed independently so "3 pm tomorrow" works too.
_DIGITS = "零一二三四五六七八九"
_CN_NUM = r"(?:\d{1,2}|[零〇一二两三四五六七八九十]{1,3})"
_WEEK = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_EN_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
           "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_OFFSETS = {"今天": 0, "明天": 1, "后天": 2, "大后天": 3, "今晚": 0, "明早": 1,
            "明晚": 1, "today": 0, "tonight": 0, "tomorrow": 1, "day after tomorrow": 2}
_DAY = re.compile(
    r"(?<!\d)(?P<iso>\d{4}-\d{2}-\d{2})(?!\d)"
    r"|(?:(?P<year>\d{4})年)?(?P<month>\d{1,2})月(?P<day>\d{1,2})[日号]"
    r"|(?P<relative>大后天|后天|明天|今天|今晚|明早|明晚|\b(?:day after tomorrow|tomorrow|today|tonight)\b)"
    rf"|(?P<cn_days>{_CN_NUM})天后|\bin (?P<days>\d{{1,3}}) days?\b"
    r"|\bin (?P<days_word>one|two|three|four|five|six|seven|eight|nine|ten) days?\b"
    r"|(?P<cn_week>下|本|这)?(?:周|星期)(?P<cn_dow>[一二三四五六日天])"
    r"|\b(?:(?P<week>next|this) )?(?P<dow>" + "|".join(_WEEK) + r")\b", re.I,
)
_CLOCK = re.compile(
    rf"(?:(?P<part>凌晨|清晨|早上|上午|中午|下午|傍晚|晚上)\s*)?(?P<cn_hour>{_CN_NUM})[点时]"
    rf"(?:(?P<quarter>半|一刻|三刻)|(?P<cn_min>{_CN_NUM})分?)?"
    r"|(?P<special>\b(?:noon|midnight)\b|中午|午夜)"
    r"|(?<!\d)(?P<hour>\d{1,2})(?::(?P<minute>\d{2})(?::(?P<second>\d{2})(?:\.\d+)?)?"
    r"(?P<offset>Z|[+-]\d{2}:?\d{2}|\s+UTC\b)?)?(?:\s*(?P<ampm>[ap]\.?m\.?(?![a-z])))?",
    re.I,
)
_AT = re.compile(r"\b(?:at|by|around|before|after)\s*$", re.I)
_DELAY = re.compile(
    r"\bin\s+(?P<count>\d{1,4}|an?|one|two|three|half an)\s+(?P<unit>hours?|minutes?)\b"
    rf"|(?P<cn_count>{_CN_NUM}|半)(?:个)?(?P<cn_unit>小时|分钟)后", re.I,
)


def _number(value: str) -> int:
    if value.isdecimal():
        return int(value)
    value = value.replace("两", "二").replace("〇", "零")
    if "十" in value:
        tens, ones = value.split("十", 1)
        return (_DIGITS.index(tens) if tens else 1) * 10 + (_DIGITS.index(ones) if ones else 0)
    return int("".join(str(_DIGITS.index(char)) for char in value))


def _resolve_day(m: re.Match, base: date | None) -> date | None:
    if m["iso"]:
        return date.fromisoformat(m["iso"])
    if m["year"]:
        return date(int(m["year"]), int(m["month"]), int(m["day"]))
    if base is None:
        return None
    if m["month"]:
        result = date(base.year, int(m["month"]), int(m["day"]))
        return result if result >= base else result.replace(year=base.year + 1)
    if m["relative"]:
        delta = _OFFSETS[m["relative"].lower()]
    elif m["cn_days"] or m["days"] or m["days_word"]:
        delta = (_EN_NUM[m["days_word"].lower()] if m["days_word"]
                 else _number(m["cn_days"] or m["days"]))
    else:
        dow = (_WEEK.index(m["dow"].lower()) if m["dow"] else
               "一二三四五六日".index(m["cn_dow"].replace("天", "日")))
        week = (m["week"] or m["cn_week"] or "").lower()
        delta = dow - base.weekday()
        if week in ("next", "下"):
            delta += 7
        elif not week:
            delta %= 7
    return base + timedelta(days=delta)


def _resolve_clock(m: re.Match, context: str) -> time:
    if m["special"]:
        return time(12 if m["special"].lower() in ("noon", "中午") else 0)
    if m["cn_hour"]:
        hour = _number(m["cn_hour"])
        minute = {"半": 30, "一刻": 15, "三刻": 45}.get(m["quarter"], 0)
        if m["cn_min"]:
            minute = _number(m["cn_min"])
    else:
        hour, minute = int(m["hour"]), int(m["minute"] or 0)
    period = (m["ampm"] or m["part"] or "").lower().replace(".", "")
    if not period:
        hint = re.search(r"(morning|afternoon|evening|tonight|明晚|今晚|明早|下午|晚上|上午)\s*(?:at\s*)?$",
                         context, re.I)
        if hint:
            period = hint[1].lower()
    if period in ("am", "pm") and not 1 <= hour <= 12:
        raise ValueError("invalid 12-hour time")
    if period in ("pm", "下午", "傍晚", "晚上", "今晚", "明晚", "afternoon", "evening", "tonight"):
        if hour < 12:
            hour += 12
    elif period == "中午" and 1 <= hour <= 3:
        hour += 12
    elif period in ("am", "凌晨", "上午", "morning") and hour == 12:
        hour = 0
    result = time(hour, minute, int(m["second"] or 0))
    if m["offset"]:
        offset = m["offset"].strip().upper()
        if offset in ("Z", "UTC"):
            offset = "+00:00"
        if ":" not in offset:
            offset = offset[:3] + ":" + offset[3:]
        result = time.fromisoformat(result.isoformat() + offset)
    return result


@dataclass(frozen=True)
class _When:
    raw: str
    iso: str | None
    error: str | None = None


def _delay(m: re.Match, current: datetime | None) -> _When:
    if current is None:
        return _When(m[0], None, "missing reference date")
    count = (m["count"] or m["cn_count"]).lower()
    unit = (m["unit"] or m["cn_unit"]).lower()
    words = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "half an": 0.5, "半": 0.5}
    n = words[count] if count in words else _number(count)
    minutes = n * 60 if unit.startswith("hour") or unit == "小时" else n
    return _When(m[0], (current + timedelta(minutes=minutes)).isoformat())


def _when(text: str, current: datetime | None, zone: tz, implied_day: date | None = None) -> _When | None:
    # Prefer the destination in "rescheduled from ... to ...".
    days = list(_DAY.finditer(text))
    day = days[-1] if days else None
    clock = None
    for match in _CLOCK.finditer(text):
        if match["hour"] and not (match["minute"] or match["ampm"]):
            if not _AT.search(text, max(0, match.start()-16), match.start()):
                continue
            if match.end() < len(text) and text[match.end()] in "0123456789/-":
                continue
        if day and match.start() < day.end() and match.end() > day.start():
            continue
        if len(days) > 1 and match.start() < day.end():
            continue
        clock = match
    delay = _DELAY.search(text) if not day and not clock else None
    parts = [item for item in (day, clock, delay) if item]
    if not parts:
        return None
    raw = text[min(m.start() for m in parts):max(m.end() for m in parts)].strip()
    try:
        if delay:
            return _delay(delay, current)
        base = current.date() if current else None
        resolved = _resolve_day(day, base) if day else implied_day or base
        tod = _resolve_clock(clock, text[:clock.start()]) if clock else None
        if resolved is None:
            return _When(raw, None, "missing reference date")
        if tod is None:
            return _When(raw, resolved.isoformat())
        start = _local(datetime.combine(resolved, tod), zone)
        return _When(raw, start.isoformat())
    except (ValueError, OverflowError):
        return _When(raw, None, "invalid date or time")


# Labelled identifiers only. A digit prevents "order confirmed" becoming an ID.
_REF = re.compile(
    r"(?:(?P<tracking>\btracking|运单|快递单?|物流单?|追踪|跟踪)"
    r"|(?P<ticket>\b(?:support\s+)?ticket|工单|票据?|服务单)"
    r"|(?P<order>\border|订单|订购单))"
    r"(?:\s*(?:number|code|id|no\.?|编号|号码|号|单号))?"
    r"\s*(?:(?:is\b|为|是)\s*)?[:#=]*\s*"
    r"(?P<id>[a-z0-9]+(?:[-_][a-z0-9]+)*)", re.I,
)
_AMOUNT = r"(?<![\d.])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?(?!\d|\.\d)"
_MONEY = re.compile(
    rf"(?P<prefix>(?<![a-z])(?:USD|CNY|RMB)|人民币|美元|美金|US\$|\$|¥)\s*(?P<value>{_AMOUNT})"
    rf"|(?P<amount>{_AMOUNT})\s*(?P<suffix>美元|美金|人民币|元|块钱?|USD\b|CNY\b|RMB\b|dollars?\b|yuan\b)",
    re.I,
)


def _fields(text: str) -> tuple[list[dict], list[dict]]:
    refs, amounts = {}, {}
    for match in _REF.finditer(text):
        code = match["id"]
        if not any(ch.isdigit() for ch in code):
            continue
        kind = next(key for key in ("order", "ticket", "tracking") if match[key])
        refs.setdefault((kind, code.upper()), {"type": kind, "id": code})
    for match in _MONEY.finditer(text):
        unit = (match["prefix"] or match["suffix"]).lower()
        currency = "CNY" if unit in ("cny", "rmb", "人民币", "¥", "元", "块", "块钱", "yuan") else "USD"
        value = Decimal((match["value"] or match["amount"]).replace(",", ""))
        amounts[currency, value] = {"currency": currency, "amount": f"{value:.2f}"}
    return list(refs.values()), list(amounts.values())


_BOOK = re.compile(r"\b(?:appointment|meeting|book(?:ing|ed)?|reserv(?:ation|ed?|ing)|visit|schedule[ds]?|"
                   r"meet|how about|available|let's do|set for)\b"
                   r"|预约|预订|预定|约在|约到|订在|安排在|见面|面谈|上门|会议|就诊|挂号|时间是|定在|到店|面试", re.I)
_CHANGE = re.compile(r"\b(?:reschedul(?:e[ds]?|ing)|postpon(?:e[ds]?|ing)|mov(?:e[d]?|ing) (?:it|to|from|the |my |our ))"
                     r"|改期|改到|改在|改为|改成|改约|推迟|延期|调整到|调整为", re.I)
_DECLINE = re.compile(r"^no$|\b(?:declin(?:e|ed)|cancel(?:led|ed)?|no thanks|not interested|can't make it|cannot make it|"
                      r"won't attend|do not want|don't want|no longer need)\b"
                      r"|拒绝|取消|不需要|不用了|不方便|不去了|不参加|没兴趣|不约了|无法参加|不接受", re.I)
_PENDING = re.compile(r"\b(?:unconfirmed|not (?:yet )?(?:confirmed|booked)|pending|awaiting confirmation)\b"
                      r"|^(?:is|has|was)\b.*\b(?:confirmed|booked)\b"
                      r"|待确认|尚未确认|未确认|没有确认|没确认|还没定|无法确认|不确定|确认.{0,8}吗", re.I)
_ACCEPT = re.compile(r"\b(?:confirmed|i confirm|booked|reserved|scheduled|all set|is set for|sounds good|works for me|see you)\b"
                     r"|(?:^|\s)(?:yes|okay|ok|agreed|perfect)(?:$|\s)"
                     r"|确定|确认(?!信|函|邮件|短信|码|单)|已约好|约好了|已预[约订]|预约成功|预订成功|预定成功|订好了|安排好了|"
                     r"已(?:经)?(?:为|帮|给)?[您你]?(?:预约|预订|安排|约定)|就这么定|就定在|没问题|好的|可以的|到时见|不见不散", re.I)
_CALLBACK = re.compile(r"\b(?:call[ -]?back|call (?:me|us|you|them) (?:back|later|again)|return (?:my|your|the) call|"
                       r"(?:please |will |'ll )call (?:me|us|you)|get back to (?:me|you|us)|call me)\b"
                       r"|回[拨电访呼]|回个电话|打回|再打|给.{0,4}打电话|稍后联系|再联系|电话联系", re.I)
_REQUEST = re.compile(r"\b(?:please|could you|can you|would you|you (?:should|must|need to)|remind me to)\b"
                      r"|^(?:call me|send me|i need a callback)\b|请|麻烦|能否|能不能|需要您|需要你|别忘|给我回", re.I)
_COMMIT = re.compile(r"\b(?:i|we)(?:'ll| will| can| am going to| are going to| promise to)\b"
                     r"|\b(?:will be|will receive|promised)\b|我(?:们)?(?:会|将|来|负责|保证|承诺)|承诺|保证|尽快|将于", re.I)
_TASK = re.compile(
    r"\b(?:send|email|mail|text|share|provide|forward|submit|upload|bring|prepare|pay|refund|"
    r"check|verify|investigate|follow[ -]?up|contact|update|deliver|ship|reply|respond|"
    r"call|review|sign|complete|return|process|escalate|issue|resolve|remind|notify|arrive|reach out|"
    r"shipped|delivered|delivery|sent|refunded|receive|processed|resolved)\b"
    r"|发送|发给|寄给|发货|寄出|发出|发.{0,6}(?:邮件|短信|资料|账单|发票|链接)|"
    r"提供|提交|上传|携带|带上|准备|支付|付款|退款|退还|到账|核实|检查|查询|跟进|联系|通知|"
    r"更新|送达|回复|答复|处理|解决|完成|确认一下|补交|提醒|转交|开具|补发", re.I,
)
_NO_TASK = re.compile(r"\b(?:do not|don't|won't|no need to|already|cannot|can't)\b"
                      r"|无需|不用|不必|不要|不会|别再|已经|已发|已付|已回", re.I)


def _bare_time(text: str, when: _When | None) -> bool:
    if not when:
        return False
    rest = text.replace(when.raw, "", 1).strip()
    return bool(re.fullmatch(r"(?:the|on|at|for|by|how about|please|then|instead|works|"
                             r"morning|afternoon|evening|就|那就|在|是|的|吧|可以吗|行吗|怎么样|上午|下午|晚上|\s)*",
                             rest, re.I))


def _clauses(text: str, current: datetime | None, zone: tz):
    # Keep decimal points, thousands separators and the date/clock pair together.
    text = re.sub(r"([apAP])\.[mM]\.(?=\s+[A-Z])", r"\1m.", text)
    text = re.sub(r"([ap])\.m\.", r"\1m", text, flags=re.I)
    text = re.sub(r"(?<=\d)\.(?=\d\d\s*[ap]m\b)", ":", text, flags=re.I)
    text = re.sub(r"\bNo\.(?=\s*[#:\w-]*\d)", "No", text, flags=re.I)
    text = re.sub(r",\s*(?=(?:at\s+)?\d{1,2}(?::|\s*[ap]m|点)|上午|下午|晚上|中午)", " ", text, flags=re.I)
    for sentence in re.split(r"[。!?;\n]+|\.(?!\d)|\s+(?:and|but)\s+(?=(?:i|we|please|can you|could you)\b)",
                             text, flags=re.I):
        previous, previous_time = "", None
        parts = (s.strip() for s in re.split(r",(?!\d{3}\b)", sentence))
        for index, part in enumerate(filter(None, parts)):
            when = _when(part, current, zone)
            if previous:
                # Attach a standalone deadline across a pause, in either order.
                # Keep independent dates in "confirmed, tomorrow, I'll send ... Friday".
                if not previous_time and _bare_time(part, when) and (
                        _TASK.search(previous) or _CALLBACK.search(previous)):
                    previous, previous_time = previous + ", " + part, when
                    continue
                if index == 1 and not when and _bare_time(previous, previous_time) and (
                        _TASK.search(part) or _CALLBACK.search(part)):
                    previous += ", " + part
                    continue
                yield previous, previous_time
            previous, previous_time = part, when
        if previous:
            yield previous, previous_time


def _decision(text: str, previous: str, callback: bool, task: bool) -> str:
    if _DECLINE.search(text):
        return "declined"
    if _PENDING.search(text):
        return "unresolved"
    if _CHANGE.search(text):
        return "rescheduled"
    if callback:
        if previous in ("confirmed", "rescheduled"):
            return previous
        return "callback_needed"
    if not task and _ACCEPT.search(text) and not _REQUEST.search(text):
        # A brief acknowledgment does not undo a more specific decision.
        if previous == "rescheduled" or (previous in ("declined", "callback_needed") and not _BOOK.search(text)):
            return previous
        return "confirmed"
    return previous


_STATUS_ZH = {
    "confirmed": "已确认",
    "rescheduled": "已改期",
    "declined": "已拒绝",
    "callback_needed": "待回电",
    "unresolved": "待确认",
}


def _booking_record(outcome: str, appointment: dict | None, references: list[dict],
                    actions: list[dict], promises: list[dict], warnings: list[str]) -> dict:
    """Build the small, JSON-only record consumed by CallPilot's Bookings tab."""
    has_ics = bool(appointment and appointment.get("start") and outcome != "declined")
    if appointment and appointment.get("start"):
        title = "Appointment"
    elif outcome == "callback_needed":
        title = "Callback"
    else:
        title = "Post-call follow-up"
    reference_id = None
    for kind in ("order", "ticket", "tracking"):
        reference_id = next((item["id"] for item in references if item["type"] == kind), None)
        if reference_id is not None:
            break
    note_lines = []
    if appointment:
        note_lines.append(f"Appointment phrase: {appointment['raw']}")
    if promises:
        note_lines.append("Promises: " + " | ".join(item["text"] for item in promises))
    if actions:
        note_lines.append("Follow-up: " + " | ".join(item["text"] for item in actions))
    note_lines.extend(f"Check: {warning}" for warning in warnings)
    return {
        "title": title,
        "scheduled_at": appointment.get("start") if appointment else None,
        "reference_id": reference_id,
        "status_zh": _STATUS_ZH[outcome],
        "notes": "\n".join(note_lines),
        "has_ics": has_ics,
    }


def analyze(transcript: str, *, now: datetime | str | None = None, timezone: str = "Asia/Shanghai",
            format: str = "auto", call_id: str | None = None) -> dict[str, Any]:
    """Return a JSON-compatible recap. The clock is supplied by the caller or transcript."""
    if timezone not in _ZONES:
        raise ValueError("timezone must be UTC or Asia/Shanghai")
    zone = _ZONES[timezone]
    turns = parse_transcript(transcript, format)
    anchors = [_anchor(turn.timestamp, zone) for turn in turns]
    reference = (_local(now, zone) if now is not None else
                 next((stamp for stamp in anchors if stamp is not None), None))
    lines = [unicodedata.normalize("NFKC", t.text).replace("’", "'") for t in turns]
    reference_time = reference.isoformat() if reference else None
    if not call_id:
        # Distinguish unrelated calls that happen to reserve the same slot.
        source = json.dumps([reference_time, timezone, [(t.speaker, line) for t, line in zip(turns, lines)]])
        call_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "urn:postcall:transcript:" + source))
    references, amounts = _fields("\n".join(lines))
    outcome = "unresolved"
    appointment = None
    promises, actions, warnings = [], [], []
    current = reference
    for turn, line, stamp in zip(turns, lines, anchors):
        if now is None and stamp is not None:
            current = stamp
        for clause, when in _clauses(line, current, zone):
            request = bool(_REQUEST.search(clause))
            commit = bool(_COMMIT.search(clause))
            negated = bool(_NO_TASK.search(clause))
            callback = bool(_CALLBACK.search(clause)) and not negated
            verb = _TASK.search(clause)
            # A noun, as in "your refund" or "the call is booked", is not a task.
            imperative = verb is not None and verb.start() == 0 and not _MONEY.search(clause)
            actionable = request or commit or (not _BOOK.search(clause) and (when is not None or imperative))
            task = callback or bool(verb and actionable and not negated)
            outcome = _decision(clause, outcome, callback, task)
            if _DECLINE.search(clause):
                appointment = None
                continue
            prior = appointment
            if _CHANGE.search(clause) and not task:
                # Keep the date for clock-only corrections, clear obsolete slots.
                appointment = None
            slot = not task and when and (_BOOK.search(clause) or _CHANGE.search(clause)
                                          or _ACCEPT.search(clause) or _bare_time(clause, when))
            if slot and prior and prior["start"] and not _DAY.search(clause):
                when = _when(clause, current, zone, date.fromisoformat(prior["start"][:10]))
            if (task or slot) and when and when.error:
                warning = f"{when.error}: {when.raw}"
                if warning not in warnings:
                    warnings.append(warning)
            if task:
                owner = turn.speaker
                if request and not commit:
                    owner = {"caller": "assistant", "assistant": "caller"}.get(owner, "unknown")
                item = {"text": clause, "owner": owner, "due": when.iso if when else None}
                if item not in actions:
                    actions.append(item)
                if commit or (when and not request):
                    promise = {"speaker": turn.speaker, "text": clause, "due": item["due"],
                               "raw": when.raw if when else None}
                    if promise not in promises:
                        promises.append(promise)
            elif slot:
                appointment = {"start": when.iso, "raw": when.raw, "speaker": turn.speaker}
    booking_record = _booking_record(outcome, appointment, references, actions, promises, warnings)
    return {"call_id": call_id, "turn_count": len(turns), "timezone": timezone,
            "reference_time": reference_time,
            "outcome": outcome, "appointment": appointment, "promises": promises,
            "references": references, "amounts": amounts, "actions": actions, "warnings": warnings,
            "booking_record": booking_record}


def _md(text: str) -> str:
    text = " ".join(text.split()).replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_\[\]~|])", r"\\\1", text)


def _recap_lines(recap: dict, markdown: bool) -> list[str]:
    def field(label: str, value: str) -> str:
        return f"**{label}**  {value}" if markdown else f"{label}  {value}"

    escape = _md if markdown else str
    lines = [field("Outcome", recap["outcome"].replace("_", " "))]
    event = recap["appointment"]
    if event:
        start = event["start"]
        when = start.replace("T", " ") if start else escape(event["raw"])
        lines.append(field("Appointment", f"{when} ({recap['timezone']})"))
    if recap["references"]:
        refs = [f"{r['type']} {escape(r['id'])}" for r in recap["references"]]
        lines.append(field("References", " · ".join(refs)))
    if recap["amounts"]:
        money = [f"{a['currency']} {a['amount']}" for a in recap["amounts"]]
        lines.append(field("Amounts", " · ".join(money)))
    if recap["actions"]:
        lines.append("**Follow-up**" if markdown else "Follow-up")
        for item in recap["actions"]:
            due = " — " + item["due"].replace("T", " ") if item["due"] else ""
            lines.append(f"- {item['owner']} · {escape(item['text'])}{due}")
    for warning in recap["warnings"]:
        lines.append(field("Check", escape(warning)))
    return lines


def render_markdown(recap: dict) -> str:
    """Promises already appear with their deadlines in the follow-up list."""
    return "## Post-call recap\n\n" + "  \n".join(_recap_lines(recap, True))


def _fit(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit - 3].decode("utf-8", "ignore").rstrip() + "…"


def _notion_text(content: str) -> dict:
    return {"type": "text", "text": {"content": content}}


def webhook_payload(recap: dict, platform: str, *, page_id: str | None = None) -> dict:
    """Return the actual HTTP request body without credentials or transport."""
    if platform == "feishu":
        content = _fit("\n".join(_recap_lines(recap, True)), 4000)
        return {"msg_type": "interactive", "card": {
            "header": {"template": "blue", "title": {"tag": "plain_text", "content": "Post-call recap"}},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
        }}
    if platform == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": _fit(render_markdown(recap), 4096)}}
    if platform == "notion":
        if not page_id:
            raise ValueError("Notion requires a parent page ID (--page-id)")
        page_id = str(uuid.UUID(page_id))
        title = "Post-call recap · " + recap["outcome"].replace("_", " ")
        content = _fit("\n".join(_recap_lines(recap, False)), 100_000)
        # Each chunk fits even when every code point takes two UTF-16 units.
        blocks = [{"object": "block", "type": "paragraph",
                   "paragraph": {"rich_text": [_notion_text(content[i:i+1000])]}}
                  for i in range(0, len(content), 1000)]
        return {"parent": {"type": "page_id", "page_id": page_id},
                "properties": {"title": {"type": "title", "title": [_notion_text(title)]}},
                "children": blocks}
    raise ValueError("platform must be feishu, wecom or notion")


# RFC 5545 TEXT encoding precedes UTF-8 octet folding. Continuation spaces count.
def _ics_text(value: str) -> str:
    value = re.sub(r"\r\n?", "\n", value)
    value = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", value)
    return (value.replace("\\", "\\\\").replace("\n", "\\n")
            .replace(",", "\\,").replace(";", "\\;"))


def _fold(line: str) -> str:
    parts = []
    size = 0
    for char in line:
        length = len(char.encode("utf-8"))
        if size + length > 75:
            parts.append("\r\n ")
            size = 1
        parts.append(char)
        size += length
    return "".join(parts)


_SHANGHAI = (
    "BEGIN:VTIMEZONE", "TZID:Asia/Shanghai", "BEGIN:STANDARD",
    "DTSTART:19700101T000000", "TZOFFSETFROM:+0800", "TZOFFSETTO:+0800",
    "TZNAME:CST", "END:STANDARD", "END:VTIMEZONE",
)


def generate_ics(recap: dict, *, timezone: str | None = None, duration: int = 30,
                 summary: str = "Appointment", location: str = "", description: str | None = None) -> str:
    """Create a standalone calendar event, including CRLF and final terminator."""
    appointment = recap["appointment"]
    if not appointment or not appointment["start"] or recap["outcome"] == "declined":
        raise ValueError("no appointment with a resolved date")
    if type(duration) is not int or duration <= 0:
        raise ValueError("duration must be a positive number of minutes")
    timezone = timezone or recap["timezone"]
    if timezone not in _ZONES:
        raise ValueError("timezone must be UTC or Asia/Shanghai")
    source = appointment["start"]
    utc = timezone == "UTC"
    all_day = "T" not in source
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Postcall Analyzer//EN", "CALSCALE:GREGORIAN"]
    if all_day:
        day = date.fromisoformat(source)
        start_text = day.strftime("%Y%m%d")
        end_text = (day + timedelta(days=1)).strftime("%Y%m%d")
        params = ";VALUE=DATE"
    else:
        start = _local(source, _ZONES[timezone])
        end = start + timedelta(minutes=duration)
        pattern = "%Y%m%dT%H%M%S" + ("Z" if utc else "")
        start_text, end_text = start.strftime(pattern), end.strftime(pattern)
        params = "" if utc else ";TZID=Asia/Shanghai"
        if not utc:
            lines.extend(_SHANGHAI)

    stamp = _local(recap["reference_time"] or source, _ZONES[recap["timezone"]]).astimezone(tz.utc)
    identity = recap.get("call_id") or json.dumps(
        [source, recap.get("reference_time"), recap.get("references", [])], sort_keys=True
    )
    uid = uuid.uuid5(uuid.NAMESPACE_URL, "urn:postcall:event:" + identity)
    status = "CONFIRMED" if recap["outcome"] in ("confirmed", "rescheduled") else "TENTATIVE"
    lines.extend(["BEGIN:VEVENT", f"UID:{uid}@postcall.local",
                  stamp.strftime("DTSTAMP:%Y%m%dT%H%M%SZ"),
                  f"DTSTART{params}:{start_text}", f"DTEND{params}:{end_text}",
                  f"STATUS:{status}", "SUMMARY:" + _ics_text(summary)])
    if location:
        lines.append("LOCATION:" + _ics_text(location))
    if description is None:
        description = "\n".join(_recap_lines(recap, False))
    if description:
        lines.append("DESCRIPTION:" + _ics_text(description))
    lines.extend(["END:VEVENT", "END:VCALENDAR"])
    return "".join(_fold(line) + "\r\n" for line in lines)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("file", nargs="?", help="UTF-8 transcript (default stdin)")
    common.add_argument("--input", "-i", help="alternative input path, or - for stdin")
    common.add_argument("--format", choices=("auto", "text", "jsonl"), default="auto")
    common.add_argument("--now", "--reference-time", help="ISO call time for relative dates")
    common.add_argument("--timezone", "--tz", choices=_ZONES, default="Asia/Shanghai")
    common.add_argument("--call-id", help="stable source ID for calendar UID")
    commands.add_parser("analyze", parents=[common], help="extract fields and Markdown")
    ics = commands.add_parser("ics", parents=[common], help="create a calendar event")
    ics.add_argument("--ics-timezone", choices=_ZONES, help="convert event to this output zone")
    ics.add_argument("--duration", type=int, default=30, help="minutes for a timed event")
    ics.add_argument("--summary", default="Appointment")
    ics.add_argument("--location", default="")
    ics.add_argument("--description")
    ics.add_argument("--output", "-o", help="also write a CRLF .ics file")
    hook = commands.add_parser("webhook", parents=[common], help="build a JSON request body")
    hook.add_argument("--platform", choices=("feishu", "wecom", "notion"), required=True)
    hook.add_argument("--page-id", help="parent page UUID for Notion")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        if args.input and args.file:
            raise ValueError("choose either a file argument or --input")
        filename = args.input or args.file or "-"
        transcript = (sys.stdin.buffer.read().decode("utf-8-sig") if filename == "-"
                      else Path(filename).read_text(encoding="utf-8-sig"))
        recap = analyze(transcript, now=args.now, timezone=args.timezone,
                        format=args.format, call_id=args.call_id)
        if args.command == "ics":
            calendar = generate_ics(recap, timezone=args.ics_timezone, duration=args.duration,
                                    summary=args.summary, location=args.location, description=args.description)
            if args.output:
                if filename != "-" and Path(args.output).exists() and Path(filename).samefile(args.output):
                    raise ValueError("calendar output would overwrite the input transcript")
                Path(args.output).write_bytes(calendar.encode("utf-8"))
            result = {"ics": calendar, "output": args.output}
        elif args.command == "webhook":
            result = webhook_payload(recap, args.platform, page_id=args.page_id)
        else:
            result = {**recap, "markdown": render_markdown(recap)}
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except (ValueError, OSError, OverflowError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
