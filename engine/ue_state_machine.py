"""Deterministic, keyboard-first UI contract for a macOS voice dialer."""

from __future__ import annotations

import argparse
import json
import sys
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Iterable

FILL_LIMIT_MS = 3000
FAILOVER_MS = 600
BADGE_LIMIT_MS = 50
UNDO_MS = 3000
MAX_TIME_MS = (1 << 63) - 1  # Swift Int64


class State(str, Enum):
    PREFLIGHT = "preflight"
    QUICK_CONTACT = "quick_contact"
    SLOT_FILL = "slot_fill"
    READY = "ready"
    FAILOVER_MODAL = "failover_modal"
    ACTIVE_CALL = "active_call"
    HUMAN_TAKEOVER = "human_takeover"
    HANGUP_PENDING = "hangup_pending"
    RECAP = "recap"


# The first control is the initial focus. Modal and recap controls are actions.
CONTROLS = {
    State.PREFLIGHT: ("health",),
    State.QUICK_CONTACT: ("contact",),
    State.SLOT_FILL: ("fill",),
    State.READY: ("dial",),
    State.FAILOVER_MODAL: ("use_backup", "use_primary", "cancel"),
    State.ACTIVE_CALL: ("call", "whisper"),
    State.HUMAN_TAKEOVER: ("resume_ai",),
    State.HANGUP_PENDING: ("undo",),
    State.RECAP: ("save", "export", "new_call"),
}

# Single source for keyboard routing, direct UI action guards and key discovery.
_NAV = {"Tab": "next", "Shift+Tab": "previous", "Return": "activate"}
SHORTCUTS = {
    State.PREFLIGHT: {"Return": "health"},
    State.QUICK_CONTACT: {"Return": "contact", "Escape": "reset"},
    State.SLOT_FILL: {"Return": "fill", "Escape": "reset"},
    State.READY: {"Cmd+Return": "dial", "Escape": "reset"},
    State.FAILOVER_MODAL: {**_NAV, "Escape": "cancel"},
    State.ACTIVE_CALL: {"Cmd+T": "takeover", "Cmd+K": "whisper", "Cmd+.": "hangup"},
    State.HUMAN_TAKEOVER: {"Cmd+R": "resume_ai", "Cmd+.": "hangup"},
    State.HANGUP_PENDING: {"Cmd+Z": "undo", "Return": "undo"},
    State.RECAP: {**_NAV, "Cmd+S": "save", "Cmd+E": "export", "Cmd+N": "new_call"},
}
WHISPER_KEYS = {"Return": "send_whisper", "Escape": "blur"}
LABELS = {
    "health": ("Check call health", "检查通话环境"),
    "blocked": ("Health check failed. Press Return to retry.", "通话环境检查失败，按回车键重试。"),
    "contact": ("Ready. Choose a contact", "检查通过，选择联系人"),
    "fill": ("Fill booking details", "填写预约信息"),
    "dial": ("Start call", "开始拨号"),
    "reset": ("Return to health check", "返回通话环境检查"),
    "modal": ("High latency. Choose a route", "延迟过高，请选择线路"),
    "use_backup": ("Switch to backup", "切换到备用线路"),
    "use_primary": ("Continue on primary", "继续使用主线路"),
    "cancel": ("Cancel dialing", "取消拨号"),
    "call": ("AI speaking", "AI 通话中"),
    "takeover": ("Take over call", "人工接管通话"),
    "human": ("Human in control", "已切换到人工通话"),
    "resume_ai": ("Resume AI", "恢复 AI 通话"),
    "whisper": ("Whisper to AI", "向 AI 耳语"),
    "send_whisper": ("Send whisper", "发送耳语"),
    "sent": ("Whisper sent", "耳语已发送"),
    "blur": ("Leave whisper field", "退出耳语输入框"),
    "hangup": ("Hang up", "挂断通话"),
    "toast": ("Hanging up. Three seconds to undo", "即将挂断，三秒内可撤销"),
    "undo": ("Undo hangup", "撤销挂断"),
    "restored": ("Hangup undone", "已撤销挂断"),
    "recap": ("Call ended. Recap ready", "通话已结束，摘要已生成"),
    "save": ("Save to bookings", "保存到预约"),
    "saved": ("Saved to bookings", "已保存到预约"),
    "export": ("Export .ics", "导出 .ics"),
    "exported": ("Calendar export requested", "已请求导出日历"),
    "new_call": ("New call", "新通话"),
    "next": ("Next control", "下一个控件"),
    "previous": ("Previous control", "上一个控件"),
    "activate": ("Activate focused control", "激活焦点控件"),
    "invalid_shortcut": ("Unknown shortcut", "无效的快捷键"),
    "modifier_conflict": ("Incorrect shortcut modifiers", "快捷键修饰键冲突"),
    "unavailable": ("Action unavailable here", "当前无法执行此操作"),
    "modal_trap": ("Choose a route or press Escape", "请选择线路或按退出键取消"),
    "invalid_input": ("Check the input fields", "请检查输入内容"),
}


def label(name: str, locale: str) -> str:
    if locale not in ("en", "zh"):
        raise ValueError("locale must be en or zh")
    return LABELS[name][locale == "zh"]


@dataclass(frozen=True)
class View:
    state: State = State.PREFLIGHT
    focus: str = "health"
    now_ms: int = 0
    health: str = "unchecked"
    started_ms: int | None = None
    contact: str = ""
    slots: tuple[tuple[str, str], ...] = ()
    provider: str | None = None
    resume: tuple[State, str] | None = None
    deadline_ms: int | None = None
    saved: bool = False
    exported: bool = False

    @property
    def badge(self) -> str | None:
        return {State.ACTIVE_CALL: "ai", State.HUMAN_TAKEOVER: "human",
                State.HANGUP_PENDING: "muted"}.get(self.state)

    @property
    def recap(self) -> dict | None:
        if self.state == State.RECAP:
            return {"contact": self.contact, "slots": dict(self.slots), "provider": self.provider}
        return None

    def public(self, locale: str) -> dict:
        """SwiftUI comparison fields. Omit contact, slot values and whisper text."""
        return {
            "state": self.state.value, "now_ms": self.now_ms, "health": self.health,
            "focus": self.focus, "voiceover": label(self.focus, locale),
            "provider": self.provider, "badge": self.badge,
            "undo_deadline_ms": self.deadline_ms,
            "undo_remaining_ms": None if self.deadline_ms is None else self.deadline_ms - self.now_ms,
            "slot_count": len(self.slots), "saved": self.saved, "exported": self.exported,
        }


def _enter(view: View, state: State, **changes: Any) -> View:
    return replace(view, state=state, focus=CONTROLS[state][0], **changes)


def bindings(view: View) -> dict[str, str]:
    keys = SHORTCUTS[view.state].copy()
    if view.focus == "whisper":
        keys.update(WHISPER_KEYS)
    if keys.get("Return") == "activate":
        keys["Return"] = view.focus
    return keys


def shortcuts(locale: str = "en") -> list[dict]:
    """List the actual action of each chord, including focus-specific Return."""
    rows = []
    for state, controls in CONTROLS.items():
        for focus in controls:
            for key, action in bindings(View(state, focus)).items():
                rows.append({"state": state.value, "focus": focus, "key": key,
                             "action": action, "voiceover": label(action, locale)})
    return rows


_MODIFIERS = {"cmd": "Cmd", "command": "Cmd", "ctrl": "Ctrl", "control": "Ctrl",
              "shift": "Shift", "option": "Option", "alt": "Option"}
_GLYPHS = {"⌘": "Cmd", "⇧": "Shift", "⌥": "Option", "⌃": "Ctrl"}
_KEYS = {"enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
         "tab": "Tab", ".": "."}
_CHORDS = set(WHISPER_KEYS).union(*SHORTCUTS.values())


class Rejected(ValueError):
    """A recoverable UI rejection. The message is a localization key."""


def normalize_shortcut(key: str) -> str:
    if not isinstance(key, str) or not key.isprintable() or any(
        not c.isascii() and c not in _GLYPHS for c in key
    ):
        raise Rejected("invalid_shortcut")
    key = key.strip()
    modifiers = []
    while key and key[0] in _GLYPHS:
        modifiers.append(_GLYPHS[key[0]])
        key = key[1:].lstrip()
    *prefix, base = [token.strip().lower() for token in key.split("+")]
    for token in prefix:
        if token not in _MODIFIERS:
            raise Rejected("invalid_shortcut")
        modifiers.append(_MODIFIERS[token])
    if len(modifiers) != len(set(modifiers)):
        raise Rejected("modifier_conflict")
    if len(base) == 1 and "a" <= base <= "z":
        base = base.upper()
    elif base in _KEYS:
        base = _KEYS[base]
    else:
        raise Rejected("invalid_shortcut")
    chord = "+".join([*modifiers, base])
    if chord not in _CHORDS:
        if any(k.split("+")[-1] == base for k in _CHORDS):
            raise Rejected("modifier_conflict")
        raise Rejected("invalid_shortcut")
    return chord


def _route(view: View, action: str | None, key: str | None) -> str:
    available = bindings(view)
    if key is not None:
        action = available.get(normalize_shortcut(key))
    if action in available.values():
        return action
    if view.state in (State.FAILOVER_MODAL, State.RECAP) and action in CONTROLS[view.state]:
        return action  # Click on a control other than the currently focused one.
    raise Rejected("modal_trap" if view.state == State.FAILOVER_MODAL else "unavailable")


def _ms(value: Any) -> bool:
    return type(value) is int and value >= 0


def _timestamp(now_ms: int, delay_ms: int) -> int:
    result = now_ms + delay_ms
    if result > MAX_TIME_MS:
        raise ValueError("virtual timestamp exceeds the Swift Int64 range")
    return result


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


_FIELDS = {"health": "healthy", "contact": "contact", "fill": "slots", "dial": "latency_ms",
           "takeover": "badge_ms", "send_whisper": "text"}


def _apply(v: View, action: str, data: dict) -> View:
    """Reduce a routed action. Only dialing and badge rendering consume time."""
    field = _FIELDS.get(action)
    if data.keys() - ({field} if field else set()):
        raise Rejected("invalid_input")
    value = data.get(field)
    if action == "health":
        if type(value) is not bool:
            raise Rejected("invalid_input")
        if not value:
            return replace(v, health="blocked")
        return _enter(v, State.QUICK_CONTACT, health="ready", started_ms=v.now_ms)
    if action in ("reset", "new_call"):
        return View(now_ms=v.now_ms)
    if action == "contact":
        if not _text(value):
            raise Rejected("invalid_input")
        return _enter(v, State.SLOT_FILL, contact=value.strip())
    if action == "fill":
        if not isinstance(value, dict) or not value or not all(
            _text(k) and _text(s) for k, s in value.items()
        ):
            raise Rejected("invalid_input")
        slots = tuple(sorted((k.strip(), s.strip()) for k, s in value.items()))
        if len(dict(slots)) != len(slots):
            raise Rejected("invalid_input")
        return _enter(v, State.READY, slots=slots)
    if action == "dial":
        if not _ms(value):
            raise Rejected("invalid_input")
        v = replace(v, now_ms=_timestamp(v.now_ms, value))
        if value > FAILOVER_MS:
            return _enter(v, State.FAILOVER_MODAL)
        return _enter(v, State.ACTIVE_CALL, provider="primary")
    if action in ("next", "previous"):
        controls = CONTROLS[v.state]
        index = controls.index(v.focus) + (1 if action == "next" else -1)
        return replace(v, focus=controls[index % len(controls)])
    if action == "cancel":
        return _enter(v, State.READY)
    if action in ("use_primary", "use_backup"):
        return _enter(v, State.ACTIVE_CALL, provider=action.removeprefix("use_"))
    if action == "whisper":
        return replace(v, focus="whisper")
    if action == "send_whisper" and not _text(value):
        raise Rejected("invalid_input")
    if action in ("blur", "send_whisper", "resume_ai"):
        return _enter(v, State.ACTIVE_CALL)
    if action == "takeover":
        delay = data.get("badge_ms", 0)
        if not _ms(delay):
            raise Rejected("invalid_input")
        return _enter(v, State.HUMAN_TAKEOVER, now_ms=_timestamp(v.now_ms, delay))
    if action == "hangup":
        return _enter(v, State.HANGUP_PENDING, resume=(v.state, v.focus),
                      deadline_ms=_timestamp(v.now_ms, UNDO_MS))
    if action == "undo":
        state, focus = v.resume
        return replace(v, state=state, focus=focus, resume=None, deadline_ms=None)
    if action == "save":
        return replace(v, saved=True)
    if action == "export":
        return replace(v, exported=True)
    raise Rejected("unavailable")


def _expire(view: View) -> View:
    return _enter(view, State.RECAP, now_ms=view.deadline_ms, resume=None, deadline_ms=None)


@dataclass(frozen=True)
class Transition:
    before: View
    after: View
    action: str
    error: str | None = None
    locale: str = "en"

    @property
    def accepted(self) -> bool:
        return self.error is None

    @property
    def effect(self) -> str | None:
        if self.accepted:
            if self.action == "save" and not self.before.saved:
                return "save_to_bookings"
            if self.action == "export" and not self.before.exported:
                return "export_ics"
            if self.action == "send_whisper":
                return "send_whisper"
        return None

    def announcement(self, locale: str | None = None) -> str:
        if locale is None:
            locale = self.locale
        if self.error:
            return label(self.error, locale)
        if self.action == "advance":
            return ""
        if self.after.health == "blocked":
            return label("blocked", locale)
        messages = {"takeover": "human", "hangup": "toast", "expire": "recap",
                    "save": "saved", "export": "exported", "send_whisper": "sent"}
        if self.action == "undo" or (self.action == "dial" and self.after.state == State.FAILOVER_MODAL):
            intro = "restored" if self.action == "undo" else "modal"
            separator = "。" if locale == "zh" else ". "
            return label(intro, locale) + separator + label(self.after.focus, locale)
        return label(messages.get(self.action, self.after.focus), locale)

    def public(self, locale: str | None = None) -> dict:
        if locale is None:
            locale = self.locale
        return {**self.after.public(locale), "from_state": self.before.state.value,
                "action": self.action, "accepted": self.accepted, "error": self.error,
                "announcement": self.announcement(locale), "effect": self.effect}


class UEStateMachine:
    """Use dispatch for clicks/keys and advance for deterministic timer delivery."""

    def __init__(self, locale: str = "en"):
        label("health", locale)
        self.locale = locale
        self._view = View()
        self._history: list[Transition] = []

    @property
    def view(self) -> View:
        return self._view

    @property
    def history(self) -> tuple[Transition, ...]:
        return tuple(self._history)

    def _record(self, view: View, action: str, error: str | None = None) -> Transition:
        event = Transition(self._view, view, action, error, self.locale)
        self._history.append(event)
        self._view = view
        return event

    def advance(self, ms: int) -> Transition:
        if not _ms(ms):
            raise ValueError("ms must be a non-negative integer")
        target = _timestamp(self.view.now_ms, ms)
        deadline = self.view.deadline_ms
        if deadline is not None and target >= deadline:
            event = self._record(_expire(self.view), "expire")
            if target == deadline:
                return event
        return self._record(replace(self.view, now_ms=target), "advance")

    def dispatch(self, /, action: str | None = None, *, key: str | None = None,
                 after_ms: int = 0, **data: Any) -> Transition:
        if (key is None) == (action is None):
            raise ValueError("supply exactly one of action or key")
        if action is not None and not _text(action):
            raise ValueError("action must be a non-empty string")
        if not _ms(after_ms):
            raise ValueError("after_ms must be a non-negative integer")
        if action == "advance":
            if set(data) != {"ms"} or after_ms:
                raise ValueError("advance requires only ms")
            return self.advance(data["ms"])
        if after_ms:
            self.advance(after_ms)
        try:
            action = _route(self.view, action, key)
            updated = _apply(self.view, action, data)
        except Rejected as exc:
            return self._record(self.view, "shortcut" if key is not None else "action", str(exc))
        return self._record(updated, action)


def _check_event(event: Transition) -> str | None:
    """Reconstruct the legal change using only observable input and elapsed time."""
    a, b, action = event.before, event.after, event.action
    elapsed = b.now_ms - a.now_ms
    if not _ms(b.now_ms) or b.now_ms > MAX_TIME_MS or elapsed < 0:
        return "clock moved backwards or is invalid"
    if b.deadline_ms is not None and not 0 <= b.deadline_ms <= MAX_TIME_MS:
        return "invalid undo deadline"
    if not event.accepted:
        if a != b:
            return "rejected input changed the view"
        if event.action not in ("shortcut", "action") or event.error not in (
            "invalid_shortcut", "modifier_conflict", "unavailable", "modal_trap", "invalid_input"
        ):
            return "invalid rejection record"
        return None
    if a.deadline_ms is not None and b.now_ms >= a.deadline_ms and action != "expire":
        return "skipped undo deadline"
    if action == "expire":
        if a.state != State.HANGUP_PENDING or b.now_ms != a.deadline_ms:
            return "expiry outside the undo deadline"
        expected = _expire(a)
    elif action == "advance":
        expected = replace(a, now_ms=b.now_ms)
    else:
        if action == "dial" and (b.state == State.FAILOVER_MODAL) != (elapsed > FAILOVER_MS):
            return "incorrect failover threshold"
        if action == "hangup" and b.deadline_ms != a.now_ms + UNDO_MS:
            return "incorrect undo duration"
        if action == "undo" and (b.state, b.focus) != a.resume:
            return "undo lost the prior mode or focus"
        if action == "takeover" and b.badge != "human":
            return "missing human badge"
        inputs = {"health": b.health == "ready", "contact": b.contact, "fill": dict(b.slots),
                  "dial": elapsed, "takeover": elapsed, "send_whisper": "sample"}
        data = {_FIELDS[action]: inputs[action]} if action in _FIELDS else {}
        try:
            _route(a, action, None)
            expected = _apply(a, action, data)
        except Rejected:
            return "action or payload invalid for prior view"
    if expected != b or b.focus not in CONTROLS[b.state]:
        return "illegal state, focus or data change"
    return None


def verify_history(history: Iterable[Transition]) -> dict:
    """Audit the immutable trace without trusting the simulator's expectations."""
    previous = View()
    errors = []
    measurements = []
    for i, event in enumerate(history):
        if event.before != previous:
            errors.append(f"history[{i}] discontinuous view")
            break
        problem = _check_event(event)
        if problem:
            errors.append(f"history[{i}] {problem}")
            break
        previous = event.after
        if not event.accepted:
            continue
        if event.action == "fill":
            metric = "contact_and_slots"
            duration, limit = previous.now_ms - previous.started_ms, FILL_LIMIT_MS
        elif event.action == "takeover":
            metric = "takeover_badge"
            duration, limit = previous.now_ms - event.before.now_ms, BADGE_LIMIT_MS
        else:
            continue
        measurements.append({"index": i, "metric": metric, "elapsed_ms": duration,
                             "exclusive_limit_ms": limit, "ok": duration < limit})
        if duration >= limit:
            errors.append(f"history[{i}] {metric} took {duration} ms, expected < {limit} ms")
    if previous.state in (State.QUICK_CONTACT, State.SLOT_FILL):
        if previous.now_ms - previous.started_ms >= FILL_LIMIT_MS:
            errors.append("contact_and_slots timed out before completion")
    return {"ok": not errors, "errors": errors, "measurements": measurements}


# Representative values cover each guarded branch. Text and absolute timestamps
# do not affect routing. Preserve focus, provider, resume target and recap flags.
_SAMPLES = {
    "health": ({"healthy": False}, {"healthy": True}),
    "contact": ({"contact": "Sample"},),
    "fill": ({"slots": {"time": "10:00"}},),
    "dial": ({"latency_ms": FAILOVER_MS}, {"latency_ms": FAILOVER_MS + 1}),
    "send_whisper": ({"text": "sample"},),
}


def _successors(view: View) -> set[View]:
    result = set()
    for key, action in bindings(view).items():
        for data in _SAMPLES.get(action, ({},)):
            try:
                routed = _route(view, None, key)
                target = _apply(view, routed, data)
            except Rejected:
                continue
            result.add(replace(target, now_ms=0))
    if view.deadline_ms is not None:
        result.add(replace(_expire(view), now_ms=0))
    return result


def audit_graph() -> dict:
    """Explore real keyboard/timer edges and verify a path to recap and restart."""
    queue = deque([View()])
    reverse: dict[View, set[View]] = {View(): set()}
    while queue:
        source = queue.popleft()
        for target in _successors(source):
            if target not in reverse:
                reverse[target] = set()
                queue.append(target)
            reverse[target].add(source)

    def reaching(goals: set[View]) -> set[View]:
        seen = goals.copy()
        work = list(goals)
        while work:
            for parent in reverse[work.pop()] - seen:
                seen.add(parent)
                work.append(parent)
        return seen

    restart = reaching({View()})
    finish = reaching({node for node in reverse if node.state == State.RECAP})
    dead_ends = []
    for node in reverse:
        if node not in restart or node not in finish:
            dead_ends.append({"state": node.state.value, "focus": node.focus,
                              "provider": node.provider, "health": node.health,
                              "resume_focus": node.resume[1] if node.resume else None,
                              "saved": node.saved, "exported": node.exported,
                              "can_restart": node in restart, "can_finish": node in finish})
    states = {node.state for node in reverse}
    missing = sorted(s.value for s in State if s not in states)
    controls = {(node.state, node.focus) for node in reverse}
    missing_controls = [f"{s.value}.{focus}" for s in State for focus in CONTROLS[s]
                        if (s, focus) not in controls]
    dead_ends.sort(key=lambda row: json.dumps(row, sort_keys=True))
    return {"ok": not (dead_ends or missing or missing_controls), "views": len(reverse),
            "states": sorted(s.value for s in states), "unreachable": missing,
            "unreachable_controls": missing_controls, "dead_ends": dead_ends}


def simulate(steps: list[dict], locale: str = "en") -> dict:
    """Replay a JSON script. Rejections must be explicitly expected by the step."""
    return _simulate(steps, locale, audit_graph())


def _simulate(steps: list[dict], locale: str, graph: dict) -> dict:
    if not isinstance(steps, list) or not steps:
        raise ValueError("a script must be a non-empty array")
    machine = UEStateMachine(locale)
    errors = []
    trace = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or len(step.keys() & {"action", "key"}) != 1:
            raise ValueError(f"step {i} needs exactly one of action or key")
        args = step.copy()
        expected = args.pop("expect", {})
        if not isinstance(expected, dict):
            raise ValueError(f"step {i} expect must be an object")
        try:
            event = machine.dispatch(**args)
        except ValueError as exc:
            raise ValueError(f"step {i} {exc}") from exc
        # One script step can also deliver an expiry and/or idle-time advance.
        for item in machine._history[len(trace):]:
            trace.append({**item.public(), "step": i})
        actual = trace[-1]
        if expected.keys() - actual.keys():
            raise ValueError(f"step {i} has unknown expectation fields")
        if not event.accepted and expected.get("accepted") is not False and not expected.get("error"):
            errors.append(f"step {i} unexpected rejection ({event.error})")
        for field, value in expected.items():
            if type(value) is not type(actual[field]) or value != actual[field]:
                errors.append(f"step {i} {field} mismatch (got {actual[field]!r})")
    check = verify_history(machine.history)
    errors.extend(check["errors"])
    if not graph["ok"]:
        errors.append("keyboard graph has dead ends or unreachable controls")
    return {"ok": not errors, "locale": locale, "errors": errors,
            "final": machine.view.public(locale), "measurements": check["measurements"],
            "history": trace, "graph": graph}


def example_flows() -> dict[str, list[dict]]:
    """Keyboard journeys for parity testing. Times are deterministic fixture inputs."""
    ready = [
        {"key": "Return", "healthy": True, "expect": {"state": "quick_contact"}},
        {"key": "Return", "contact": "Sample", "after_ms": 500},
        {"key": "Return", "slots": {"time": "10:00"}, "after_ms": 1200,
         "expect": {"state": "ready"}},
    ]
    primary = {"key": "Cmd+Return", "latency_ms": 600, "expect": {"badge": "ai"}}
    slow = {"key": "Cmd+Return", "latency_ms": 601, "expect": {"state": "failover_modal"}}
    finish = [
        {"key": "Cmd+.", "expect": {"undo_remaining_ms": 3000}},
        {"action": "advance", "ms": 3000, "expect": {"state": "recap"}},
        {"key": "Cmd+S", "expect": {"effect": "save_to_bookings"}},
        {"key": "Cmd+E", "expect": {"effect": "export_ics"}},
    ]
    flows = {
        "primary": [*ready, primary, {"key": "Cmd+K", "expect": {"focus": "whisper"}},
                    {"key": "Return", "text": "Confirm time"}, *finish],
        "failover": [
            *ready, slow, {"key": "Cmd+T", "expect": {"error": "modal_trap"}},
            {"key": "Shift+Tab", "expect": {"focus": "cancel"}},
            {"key": "Tab"}, {"key": "Return", "expect": {"provider": "backup"}},
            {"key": "Cmd+K"}, {"key": "Cmd+."},
            {"key": "Cmd+Z", "after_ms": 2999, "expect": {"focus": "whisper"}},
            {"key": "Cmd+T", "badge_ms": 49, "expect": {"badge": "human"}},
            {"key": "Cmd+."}, {"key": "Cmd+Z", "after_ms": 750, "expect": {"badge": "human"}},
            {"key": "Cmd+R"}, *finish,
        ],
        "recovery": [
            {"key": "Return", "healthy": False, "expect": {"health": "blocked"}},
            *ready, slow, {"key": "Escape", "expect": {"focus": "dial"}},
            slow, {"key": "Tab"}, {"key": "Return", "expect": {"provider": "primary"}},
            {"key": "Cmd+Shift+T", "expect": {"error": "modifier_conflict"}},
            {"key": "Cmd+."}, {"key": "Cmd+Z", "after_ms": 3000,
                               "expect": {"error": "unavailable", "state": "recap"}},
            {"key": "Cmd+N", "expect": {"state": "preflight"}},
        ],
    }
    return {name: [deepcopy(step) for step in steps] for name, steps in flows.items()}


def audit_flows(flows: dict[str, list[dict]] | None = None, locale: str = "en") -> dict:
    if flows is None:
        flows = example_flows()
    if not isinstance(flows, dict) or not flows:
        raise ValueError("audit input must be a non-empty object of named scripts")
    graph = audit_graph()
    summaries = {}
    for name, steps in flows.items():
        result = _simulate(steps, locale, graph)
        errors = result["errors"]
        if not any(e["state"] == "recap" for e in result["history"]):
            errors.append("journey never reached recap")
        elif result["final"]["state"] != "recap" and result["final"]["health"] != "unchecked":
            errors.append("journey ended with another call unfinished")
        summaries[name] = {"ok": not errors, "errors": errors, "final": result["final"],
                           "measurements": result["measurements"]}
    return {"ok": all(s["ok"] for s in summaries.values()), "locale": locale,
            "flows": summaries, "graph": graph}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _read_json(path: str | None) -> Any:
    if path in ("-", None):
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("simulate", "shortcuts", "audit-flows"):
        command = commands.add_parser(name)
        command.add_argument("--locale", choices=("en", "zh"), default="en")
        if name == "shortcuts":
            command.add_argument("--state", choices=[s.value for s in State])
        elif name == "simulate":
            inputs = command.add_mutually_exclusive_group()
            inputs.add_argument("script", nargs="?", help="JSON file or - for stdin (default)")
            inputs.add_argument("--flow", choices=example_flows())
        else:
            command.add_argument("script", nargs="?", help="named scripts, default built-in suite")
    try:
        args = parser.parse_args(argv)
        if args.command == "simulate":
            script = example_flows()[args.flow] if args.flow else _read_json(args.script)
            result = simulate(script, args.locale)
        elif args.command == "shortcuts":
            rows = shortcuts(args.locale)
            result = {"ok": True, "locale": args.locale,
                      "shortcuts": [r for r in rows if not args.state or r["state"] == args.state]}
        else:
            flows = _read_json(args.script) if args.script else None
            if args.script and flows is None:
                raise ValueError("audit input must contain named scripts")
            result = audit_flows(flows, args.locale)
        code = 0 if result["ok"] else 1
    except (ValueError, OSError) as exc:
        result = {"ok": False, "error": str(exc)}
        code = 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
