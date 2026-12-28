"""Local inbound call policy, transcript screening, and JSON desktop events."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from threading import Thread
import time
import unicodedata
from uuid import uuid4


ACTIONS = {"allow_ring": "响铃", "take_message": "留言", "block_hangup": "静默挂断"}
POLICIES = {"vip": "贵宾", "whitelist": "白名单", "blocklist": "黑名单"}
CATEGORIES = {
    "delivery_courier": "快递外卖",
    "property_utility": "物业水电",
    "personal_urgent": "个人急事",
    "business_inquiry": "商务咨询",
    "telemarketing_spam": "营销推销",
    "scam_suspicious": "疑似诈骗",
}
SCAM = "scam_suspicious"
SPAM = "telemarketing_spam"
MAX_TURNS = 3
TIMEOUT_SECONDS = 20.0
MAX_TURN_BYTES = 4096
Turn = str | bytes | None


def normalize_number(number: str | None) -> str | None:
    """Match complete digit strings only. Hidden caller IDs never match rules."""
    if number is None:
        return None
    text = unicodedata.normalize("NFKC", number).strip().casefold()
    if text in {"", "anonymous", "private", "unknown", "withheld", "restricted",
                "no caller id", "匿名", "未知号码", "私人号码"}:
        return None
    digits = re.sub(r"[ ().\-]", "", text)
    if digits.startswith("+"):
        digits = digits[1:]
    elif digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("00") or not re.fullmatch(r"[0-9]{3,15}", digits):
        raise ValueError("expected a phone number with 3 to 15 digits or a hidden caller ID")
    return digits


def _rule_number(number: str) -> str:
    normalized = normalize_number(number)
    if not normalized:
        raise ValueError("a rule requires a visible number")
    return normalized


# Each group contributes once per call, even with repeated words or synonyms.
# Weights of 4+ are independently strong signals. Order resolves exact ties.
_SIGNALS = {
    SCAM: [
        (5, "验证码|动态口令|短信码|银行卡密码|支付密码|密码|银行卡号|安全码|"
            "verification code|one time code|one time password|one time passcode|"
            "otp|passcode|security code|password|bank pin|your pin|card number|sms code|"
            "social security number|code we just sent|read me the code|code sent to your phone"),
        (5, "安全账户|安全帐户|公检法|涉嫌洗钱|洗钱案|通缉令|保密办案|"
            "safe account|secure account|money laundering|arrest warrant"),
        (5, "转账|转钱|汇款|打款|保证金|解冻费|手续费解冻|礼品卡|"
            "wire transfer|wire money|send money|transfer funds|transfer money|"
            "transfer your money|transfer the money|send us money|gift card|gift cards|"
            "pay in bitcoin|pay a fee"),
        (5, "共享屏幕|屏幕共享|远程控制|点击链接|点开链接|下载这个软件|"
            "share your screen|screen sharing|remote access|click the link|"
            "click this link|click on the link|install this app"),
        (5, "中奖|领取奖金|高额回报|刷单|won a prize|won the lottery|claim your prize"),
        (2, "公安局|公安机关|警察|法院|检察院|银行客服|银行|反诈中心|"
            "police|court|bank|fraud department|irs|customs"),
        (3, "涉案|涉嫌|冻结|逮捕|账户异常|账号异常|账户被盗|"
            "frozen|suspended|compromised|account is locked|under investigation|"
            "arrest|suspicious activity|unpaid taxes"),
    ],
    SPAM: [
        (5, "推销|电话营销|推广活动|促销|优惠活动|限时优惠|免费体验|"
            "telemarketing|sales call|cold call|promotion|special offer|exclusive offer|"
            "limited time offer|free trial|extended warranty|selling|sales pitch"),
        (4, "贷款|办信用卡|办理信用卡|理财产品|保险产品|房产中介|股票推荐|"
            "low interest|pre approved|credit card offer|investment opportunity|"
            "insurance plan|refinance|loan offer|personal loan"),
        (2, "保险|信用卡|理财|房产|insurance|credit card|loan|loans|investment"),
        (2, "优惠|折扣|免费|低息|折起|了解一下|discount|free|offer|deal|save money|"
            "would you like to buy"),
    ],
    "personal_urgent": [
        (5, "急事|紧急情况|急诊|急救|出事|车祸|救护车|住院|抢救|送到医院|"
            "emergency room|emergency|accident|ambulance|hospitalized|hospitalised|"
            "taken to the hospital|rushed to hospital"),
        (2, "家人|家属|妈妈|爸爸|孩子|朋友|同学|老师|学校|医院|"
            "family|mom|mum|dad|friend|daughter|son|child|wife|husband|"
            "sister|brother|teacher|school|hospital"),
        (2, "紧急|赶紧|马上回电|尽快回电|很急|urgent|urgently|immediately|"
            "right away|asap|call back now"),
    ],
    "delivery_courier": [
        (4, "快递员|快递小哥|配送员|外卖员|骑手|送快递|送外卖|顺丰|京东物流|"
            "美团外卖|饿了么|courier|delivery driver|food delivery|delivering|"
            "fedex|ups|dhl|doordash|uber eats"),
        (2, "快递|包裹|外卖|送货|配送|餐到了|package|parcel|delivery|order"),
        (2, "楼下|门口|前台|签收|取件|取餐|到了|开门|快递柜|"
            "downstairs|at the door|at your door|front door|at the gate|lobby|arrived|deliver|"
            "sign for|pick up|pickup|drop off|outside"),
    ],
    "property_utility": [
        (4, "物业管理|物业中心|物业公司|业委会|自来水公司|供电局|电力公司|"
            "燃气公司|停水|停电|漏水|电梯维修|抄表|"
            "property management|building management|landlord|utility company|"
            "power outage|water leak|water company|gas company|electric company"),
        (2, "物业|小区|业主|公寓|水费|电费|燃气|水管|电梯|"
            "property|apartment|building|electricity|gas|water|utility|elevator"),
        (2, "维修|检修|报修|维护|检查|通知|缴费|账单|管理处|门禁|"
            "maintenance|repair|repairs|inspection|bill|service outage|meter"),
    ],
    "business_inquiry": [
        (4, "商务|业务咨询|合作|报价|询价|合同|采购|面试|预约|会议|订单咨询|"
            "business inquiry|business opportunity|partnership|collaboration|quotation|quote|proposal|"
            "contract|appointment|meeting|interview|purchase order"),
        (2, "业务|公司|客户|产品|项目|服务|business|company|client|project|product|"
            "products|services"),
        (2, "咨询|洽谈|联系|安排|价格|inquiry|inquire|enquire|discuss|pricing|"
            "schedule|interested in"),
    ],
}


def _group_pattern(terms: str) -> str:
    # ASCII boundaries keep 'ups' out of 'startups' while allowing Chinese adjacency.
    alternatives = []
    for term in terms.split("|"):
        literal = re.escape(term)
        if term.isascii():
            literal = rf"(?<![a-z0-9_]){literal}(?![a-z0-9_])"
        alternatives.append(literal)
    return "(" + "|".join(alternatives) + ")"


# One capturing group per signal. Non-overlapping matches prevent e.g.
# "delivery driver" from also collecting points for "delivery".
_PATTERNS = {
    category: re.compile("|".join(_group_pattern(terms) for _, terms in groups))
    for category, groups in _SIGNALS.items()
}
_WARNING = re.compile(
    r"(?:不要|切勿|请勿)[\u3400-\u9fff]{0,8}?(?:告诉|透露|泄露|分享|提供|发送)"
    r"[\u3400-\u9fff]{0,8}?(?:验证码|密码)|"
    r"\b(?:never|do not|don't) (?:share|give|disclose|tell|send) "
    r"(?:[a-z]+ ){0,5}?(?:verification code|otp|password)\b", re.ASCII
)


def _unclassified() -> dict:
    return {"category": None, "confidence": 0.0, "risk": "unknown",
            "evidence": [], "conclusive": False}


_RETRY_PROMPTS = {
    "silence": "没听到您的声音，请说明来意。 / I didn't hear you. Why are you calling?",
    "garbled": "没听清，请再说一遍。 / I couldn't understand. Please repeat.",
    "oversized": "请简短说明来意。 / Please give a shorter reason for calling.",
}
_CORRUPT = re.compile(r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _prepare_turn(text: Turn) -> tuple[str, str | None]:
    """Bound work before Unicode normalization. Never classify a clipped prefix."""
    if text is None:
        return "", "silence"
    if len(text) > MAX_TURN_BYTES:
        return "", "oversized"
    try:
        if isinstance(text, bytes):
            text = text.decode("utf-8")
        elif len(text.encode("utf-8")) > MAX_TURN_BYTES:
            return "", "oversized"
    except UnicodeError:
        return "", "garbled"
    if _CORRUPT.search(text):
        return "", "garbled"
    normalized = unicodedata.normalize("NFKC", text).casefold().strip()
    marker = normalized.strip("[]<>() ")
    if not normalized or marker in {"silence", "silent", "no speech", "静音", "无声", "沉默"}:
        return "", "silence"
    if (marker in {"inaudible", "unintelligible", "noise", "music", "杂音", "听不清"}
            or not any(char.isalpha() for char in normalized)
            or re.fullmatch(r"(.)\1{3,}", normalized)):
        return "", "garbled"
    normalized = re.sub(r"[-‐‑–—\s]+", " ", normalized)
    normalized = re.sub(r"(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])", "", normalized)
    return _WARNING.sub(" ", normalized), None


class _Evidence:
    """Accumulate a bounded set of literal matches without storing transcripts."""

    def __init__(self) -> None:
        self.matches: dict[tuple[str, int], str] = {}

    def add(self, text: Turn) -> str | None:
        normalized, issue = _prepare_turn(text)
        if issue:
            return issue
        for category, pattern in _PATTERNS.items():
            for match in pattern.finditer(normalized):
                key = (category, match.lastindex - 1)
                self.matches.setdefault(key, match.group())
        return None

    def result(self) -> dict:
        scores: Counter[str] = Counter()
        for category, index in self.matches:
            scores[category] += _SIGNALS[category][index][0]
        if not scores:
            return _unclassified()

        # Strong fraud overrides any cover story. A weak or contested result
        # can ask for another turn but cannot trigger a ring or rejection.
        threat = next((kind for kind in (SCAM, SPAM) if scores[kind] >= 4), None)
        best = threat or max(_SIGNALS, key=lambda kind: scores[kind])
        runner_up = max(scores[kind] for kind in _SIGNALS if kind != best)
        clear = bool(threat) or (
            scores[best] >= 4 and scores[best] >= runner_up + 2 and not scores[SCAM]
        )
        confidence = min(0.99 if clear else 0.69, 0.36 + 0.11 * scores[best])
        evidence = [term for (kind, _), term in self.matches.items() if kind == best]
        risk = "medium" if scores[SCAM] or scores[SPAM] else "low"
        return {
            "category": best,
            "confidence": round(confidence, 2),
            "risk": "high" if threat == SCAM else risk,
            "evidence": evidence,
            "conclusive": clear,
        }


def _turns(turns: Turn | Iterable[Turn]) -> Iterable[Turn]:
    return (turns,) if turns is None or isinstance(turns, (str, bytes)) else turns


def classify(turns: Turn | Iterable[Turn]) -> dict:
    """Score one transcript or combine evidence from multiple caller turns."""
    evidence = _Evidence()
    for turn in _turns(turns):
        evidence.add(turn)
    return evidence.result()


def _desktop_fields(packet: dict) -> dict:
    """Also supply the UI fields when reading packets saved by older versions."""
    if packet["policy"] != "unknown":
        urgency = {"vip": "high", "whitelist": "medium", "blocklist": "low"}[packet["policy"]]
    elif packet["conclusive"]:
        urgency = {
            "personal_urgent": "critical", SCAM: "high",
            "delivery_courier": "medium", "property_utility": "medium",
        }.get(packet["category"], "low")
    else:
        urgency = "low"
    packet["urgency_level"] = urgency
    packet["suggested_buttons"] = [
        {"id": action, "label_zh": ACTIONS[action]}
        for action in sorted(ACTIONS, key=lambda item: item != packet["action"])
    ]
    return packet


def _set_action(packet: dict, action: str) -> None:
    """Keep the displayed card and the effective machine action in sync."""
    if action not in ACTIONS:
        raise ValueError(f"expected one of {', '.join(ACTIONS)}")
    packet["action"] = action
    packet["silent"] = action == "block_hangup"
    packet["overridden"] = action != packet["recommended_action"]
    if packet["policy"] in POLICIES:
        label = POLICIES[packet["policy"]]
    elif packet["category"]:
        label = f"{CATEGORIES[packet['category']]} {packet['confidence']:.0%}"
        if not packet["conclusive"]:
            label += "（待确认）"
    else:
        label = "意图不明"
    manual = "手动" if packet["overridden"] else ""
    packet["summary_zh"] = f"{label} · {manual}{ACTIONS[action]}"
    _desktop_fields(packet)


class InboundScreener:
    """Reuse one SQLite connection for policy checks, sessions and history."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db = sqlite3.connect(db_path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS rules (
                number TEXT PRIMARY KEY,
                kind TEXT NOT NULL CHECK(kind IN ('vip', 'whitelist', 'blocklist'))
            );
            CREATE TABLE IF NOT EXISTS calls (
                call_id TEXT PRIMARY KEY,
                packet TEXT NOT NULL
            );
        """)

    def __enter__(self) -> InboundScreener:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    def add_rule(self, number: str, kind: str) -> dict:
        number = _rule_number(number)
        if kind not in POLICIES:
            raise ValueError(f"expected one of {', '.join(POLICIES)}")
        with self.db:
            self.db.execute(
                "INSERT INTO rules VALUES (?, ?) "
                "ON CONFLICT(number) DO UPDATE SET kind = excluded.kind", (number, kind)
            )
        return {"number": number, "kind": kind}

    def remove_rule(self, number: str) -> bool:
        with self.db:
            result = self.db.execute("DELETE FROM rules WHERE number = ?", (_rule_number(number),))
        return result.rowcount == 1

    def list_rules(self) -> list[dict]:
        rows = self.db.execute("SELECT number, kind FROM rules ORDER BY number")
        return [{"number": number, "kind": kind} for number, kind in rows]

    def export_rules(self, path: str | Path) -> dict:
        """Atomically publish a UTF-8 rules array on the destination filesystem."""
        target = Path(path)
        database = self.db.execute("PRAGMA database_list").fetchone()[2]
        if database:
            reserved = {Path(database + suffix).resolve()
                        for suffix in ("", "-journal", "-wal", "-shm")}
            if target.resolve() in reserved or (target.exists() and target.samefile(database)):
                raise ValueError("cannot export over the active SQLite database or its sidecars")
        rules = self.list_rules()
        temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False)
        try:
            with temp:
                json.dump(rules, temp, ensure_ascii=False, indent=2)
                temp.write("\n")
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp.name, target)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        return {"exported": len(rules)}

    def import_rules(self, path: str | Path) -> dict:
        """Keep local rules and the first new rule for each normalized number."""
        try:
            rules = json.loads(Path(path).read_text(encoding="utf-8"))
        except RecursionError as error:
            raise ValueError("rule JSON is nested too deeply") from error
        if not isinstance(rules, list):
            raise ValueError("expected a JSON array of rules")

        def validated_rows():
            for index, rule in enumerate(rules):
                if (not isinstance(rule, dict) or rule.keys() != {"number", "kind"}
                        or not isinstance(rule["number"], str)
                        or not isinstance(rule["kind"], str) or rule["kind"] not in POLICIES):
                    raise ValueError(f"invalid rule at index {index}, expected number and kind")
                yield _rule_number(rule["number"]), rule["kind"]

        # One transaction rolls back earlier rows if any later row is invalid.
        with self.db:
            result = self.db.executemany(
                "INSERT INTO rules(number, kind) VALUES (?, ?) ON CONFLICT(number) DO NOTHING",
                validated_rows(),
            )
        return {"imported": result.rowcount, "skipped": len(rules) - result.rowcount}

    def check(self, number: str | None) -> dict:
        """Pre-answer read only. Never consume caller audio or create a history row."""
        number = normalize_number(number)
        row = self.db.execute("SELECT kind FROM rules WHERE number = ?", (number,)).fetchone()
        policy = row[0] if row else "unknown"
        action = {"vip": "allow_ring", "whitelist": "allow_ring",
                  "blocklist": "block_hangup"}.get(policy, "screen")
        return {"number": number, "policy": policy, "action": action,
                "silent": policy == "blocklist"}

    def start_call(
        self, number: str | None, *, max_turns: int = MAX_TURNS,
        timeout_seconds: float = TIMEOUT_SECONDS, clock: Callable[[], float] = time.monotonic,
    ) -> ScreeningSession:
        return ScreeningSession(self, self.check(number), max_turns, timeout_seconds, clock)

    def screen(
        self, number: str | None, turns: Turn | Iterable[Turn] = (), **options,
    ) -> dict:
        """Process ready-to-read turns. Live callers should drive start_call and poll."""
        session = self.start_call(number, **options)
        if session.packet is not None:
            return session.packet
        event = session.greet()
        if event["state"] == "DECIDED":
            return event
        for turn in _turns(turns):
            event = session.feed(turn)
            if event["state"] == "DECIDED":
                return event
        return session.finish()

    def _record(self, packet: dict) -> None:
        with self.db:
            self.db.execute("INSERT INTO calls VALUES (?, ?)",
                            (packet["call_id"], json.dumps(packet, ensure_ascii=False)))

    def history(self, limit: int = 20) -> list[dict]:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        rows = self.db.execute("SELECT packet FROM calls ORDER BY rowid DESC LIMIT ?", (limit,))
        return [_desktop_fields(json.loads(row[0])) for row in rows]

    def override(self, call_id: str, action: str) -> dict:
        """Change one decision without changing the recommendation or future rules."""
        row = self.db.execute("SELECT packet FROM calls WHERE call_id = ?", (call_id,)).fetchone()
        if not row:
            raise ValueError("unknown call ID")
        packet = json.loads(row[0])
        _set_action(packet, action)
        with self.db:
            self.db.execute("UPDATE calls SET packet = ? WHERE call_id = ?",
                            (json.dumps(packet, ensure_ascii=False), call_id))
        return packet


class ScreeningSession:
    """One call. A single event loop supplies finalized turns and timeout ticks."""

    def __init__(self, engine: InboundScreener, check: dict, max_turns: int,
                 timeout_seconds: float, clock: Callable[[], float]) -> None:
        if type(max_turns) is not int or max_turns < 1:
            raise ValueError("max_turns must be a positive integer")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive and finite")
        self._engine = engine
        self._check = check
        self._clock = clock
        self._deadline = clock() + timeout_seconds
        self._evidence = _Evidence()
        self.call_id = uuid4().hex
        self.max_turns = max_turns
        self.turns = 0
        self.packet: dict | None = None
        self._states: list[str] = []
        if check["action"] == "screen":
            self._states.append("GREETING")
        else:
            self._decide("policy", check["action"], _unclassified())

    @property
    def state(self) -> str:
        return self._states[-1]

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self._deadline - self._clock())

    def _prompt(self, text: str) -> dict:
        return {"call_id": self.call_id, "state": self.state, "turns": self.turns,
                "prompt": text}

    def greet(self) -> dict:
        if self.state != "GREETING":
            raise RuntimeError("greeting is only available at the start of screening")
        self._states.append("COLLECTING_INTENT")
        return self.poll() or self._prompt(
            "您好，请问您是谁，有什么事？ / Hello, who's calling and what is this about?"
        )

    def feed(self, text: Turn) -> dict:
        """Return a follow-up prompt or a final desktop packet for this turn."""
        if self.state != "COLLECTING_INTENT":
            raise RuntimeError("expected COLLECTING_INTENT")
        expired = self.poll()
        if expired:
            return expired
        issue = self._evidence.add(text)
        self.turns += 1
        result = self._evidence.result()
        if result["conclusive"]:
            return self._complete("matched", result)
        if self.turns >= self.max_turns:
            return self._complete("max_turns", result)
        if issue:
            return {**self._prompt(_RETRY_PROMPTS[issue]), "input_status": issue}
        return self._prompt("请补充具体来意。 / Could you give more details?")

    def poll(self) -> dict | None:
        """Call on silence too. A turn arriving exactly at the deadline is late."""
        if self.packet is not None:
            return self.packet
        if self.remaining_seconds == 0:
            return self._complete("timeout", self._evidence.result())
        return None

    def finish(self) -> dict:
        """Signal end of input. Repeated calls never write duplicate history."""
        return self.poll() or self._complete("end_of_input", self._evidence.result())

    def _complete(self, reason: str, result: dict) -> dict:
        if self.state == "GREETING":
            self._states.append("COLLECTING_INTENT")
        self._states.append("CLASSIFIED")
        if not result["conclusive"] or result["category"] == "business_inquiry":
            action = "take_message"
        elif result["category"] in (SCAM, SPAM):
            action = "block_hangup"
        else:
            action = "allow_ring"
        return self._decide(reason, action, result)

    def _decide(self, reason: str, action: str, result: dict) -> dict:
        packet = {
            "call_id": self.call_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "number": self._check["number"],
            "policy": self._check["policy"],
            "state": "DECIDED",
            "state_path": [*self._states, "DECIDED"],
            "turns": self.turns,
            "reason": reason,
            **result,
            "recommended_action": action,
            "override_actions": list(ACTIONS),
        }
        _set_action(packet, action)
        self._engine._record(packet)
        self._states.append("DECIDED")
        self.packet = packet
        return packet


def _emit(event: dict | list) -> None:
    print(json.dumps(event, ensure_ascii=False), flush=True)


def _live(session: ScreeningSession) -> dict:
    """Read UTF-8 caller turns one per line, emitting prompts immediately."""
    if session.packet is not None:
        return session.packet
    event = session.greet()
    if event["state"] == "DECIDED":
        return event
    _emit(event)
    lines: Queue[bytes | None | OSError] = Queue(maxsize=1)

    def read_lines() -> None:
        # A private stream lets this CLI process exit on timeout even if stdin
        # is a pipe whose writer hasn't closed it. Only the main thread uses SQL.
        try:
            with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as stream:
                # Allow CRLF at the exact byte limit. Discard the rest of a long
                # line in bounded chunks so its suffix never becomes a new turn.
                while line := stream.readline(MAX_TURN_BYTES + 2):
                    if line.endswith(b"\n"):
                        lines.put(line[:-1].removesuffix(b"\r"))
                    else:
                        lines.put(line)
                        while line and not line.endswith(b"\n"):
                            line = stream.readline(MAX_TURN_BYTES + 2)
            lines.put(None)
        except OSError as error:
            lines.put(error)

    Thread(target=read_lines, daemon=True).start()
    while True:
        try:
            line = lines.get(timeout=session.remaining_seconds)
        except Empty:
            return session.finish()
        if isinstance(line, Exception):
            raise line
        if line is None:
            return session.finish()
        event = session.feed(line)
        if event["state"] == "DECIDED":
            return event
        _emit(event)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(description=__doc__)
    db = argparse.ArgumentParser(add_help=False)
    db.add_argument("--db", default=argparse.SUPPRESS, help="SQLite path (or :memory:)")
    parser.add_argument("--db", default=os.environ.get("INBOUND_SCREENER_DB",
                                                       "inbound_screener.sqlite3"))
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", parents=[db], help="pre-answer policy only")
    check.add_argument("number")
    screen = commands.add_parser("screen", parents=[db], help="screen a call")
    screen.add_argument("number")
    screen.add_argument("turns", nargs="*", help="one quoted caller utterance per argument")
    screen.add_argument("--max-turns", type=int, default=MAX_TURNS)
    screen.add_argument("--timeout", type=float, default=TIMEOUT_SECONDS, metavar="SECONDS")
    screen.add_argument("--live", action="store_true", help="read stdin lines, emit live JSONL")
    rules = commands.add_parser("rules", parents=[db], help="manage caller rules")
    operations = rules.add_subparsers(dest="operation", required=True)
    add = operations.add_parser("add", parents=[db])
    add.add_argument("number")
    add.add_argument("kind", choices=POLICIES)
    operations.add_parser("remove", parents=[db]).add_argument("number")
    operations.add_parser("list", parents=[db])
    operations.add_parser("export", parents=[db], help="atomically export rules").add_argument("path")
    operations.add_parser("import", parents=[db], help="merge missing rules").add_argument("path")
    history = commands.add_parser("history", parents=[db], help="list decisions or override one")
    group = history.add_mutually_exclusive_group()
    group.add_argument("--limit", type=int, default=20)
    group.add_argument("--override", nargs=2, metavar=("CALL_ID", "ACTION"))
    args = parser.parse_args(argv)
    if args.command == "screen" and args.live and args.turns:
        parser.error("--live reads turns from stdin and cannot take positional turns")
    return args


def _run(engine: InboundScreener, args: argparse.Namespace) -> dict | list:
    if args.command == "check":
        return engine.check(args.number)
    if args.command == "rules":
        if args.operation == "add":
            return engine.add_rule(args.number, args.kind)
        if args.operation == "remove":
            return {"removed": engine.remove_rule(args.number)}
        if args.operation == "export":
            return engine.export_rules(args.path)
        if args.operation == "import":
            return engine.import_rules(args.path)
        return engine.list_rules()
    if args.command == "history":
        if args.override:
            return engine.override(*args.override)
        return engine.history(args.limit)

    options = {"max_turns": args.max_turns, "timeout_seconds": args.timeout}
    if args.live:
        return _live(engine.start_call(args.number, **options))
    return engine.screen(args.number, args.turns, **options)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        with InboundScreener(args.db) as engine:
            _emit(_run(engine, args))
    except (ValueError, OSError, sqlite3.Error, OverflowError) as error:
        _emit({"error": str(error)})
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
