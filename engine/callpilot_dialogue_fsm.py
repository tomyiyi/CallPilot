"""Deterministic CallPilot dialogue, slot confirmation and JSONL replay (Python 3.10+)."""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections.abc import Iterable, Iterator, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from time import perf_counter_ns


def _integer(value: int, name: str, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")


def _text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonblank string")


@dataclass(frozen=True)
class Config:
    no_speech_ms: int = 5000
    max_turn_ms: int = 30000
    silence_ms: int = 350
    barge_in_ms: int = 160
    barge_in_rms: float = 0.05

    def __post_init__(self) -> None:
        for field in ("no_speech_ms", "max_turn_ms", "silence_ms", "barge_in_ms"):
            _integer(getattr(self, field), field, 1)
        if type(self.barge_in_rms) not in (int, float) or not 0 < self.barge_in_rms <= 1:
            raise ValueError("barge_in_rms must be in (0, 1]")


def booking_schema() -> dict:
    """Return a fresh JSON-compatible schema for a reservation."""
    return {"slots": {
        "caller_name": {"type": "string", "priority": 1, "prompt": "What name should I use?"},
        "date_str": {"type": "date", "priority": 2, "prompt": "Which date?"},
        "time_slot": {"type": "time", "priority": 3, "prompt": "What time?"},
        "party_size": {"type": "integer", "min": 1, "priority": 4, "prompt": "How many guests?"},
        "notes": {"type": "string", "required": False},
    }}


def _validate_value(name: str, spec: dict, value: str | int) -> None:
    kind = spec["type"]
    if kind == "integer":
        if type(value) is not int:
            raise ValueError(f"{name} must be an integer")
        if not spec.get("min", value) <= value <= spec.get("max", value):
            raise ValueError(f"{name} outside allowed range")
    else:
        _text(value, name)
        if kind == "date":
            try:
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                    raise ValueError
                date.fromisoformat(value)
            except ValueError:
                raise ValueError(f"{name} must be a valid YYYY-MM-DD") from None
        if kind == "time" and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise ValueError(f"{name} must be a valid HH:MM")


def validate_schema(schema: dict) -> None:
    """Reject invalid or misspelled constraints before processing a call."""
    if not isinstance(schema, dict) or schema.keys() != {"slots"}:
        raise ValueError("schema must contain only a slots object")
    if not isinstance(schema["slots"], dict) or not schema["slots"]:
        raise ValueError("slots must be a nonempty object")
    for name, spec in schema["slots"].items():
        _text(name, "slot name")
        if not isinstance(spec, dict) or spec.get("type") not in ("string", "integer", "date", "time"):
            raise ValueError(f"invalid type for {name}")
        allowed = {"type", "required", "priority", "prompt", "choices"}
        if spec["type"] == "integer":
            allowed.update(("min", "max"))
            for bound in ("min", "max"):
                if bound in spec and type(spec[bound]) is not int:
                    raise ValueError(f"{name}.{bound} must be an integer")
            if "min" in spec and "max" in spec and spec["min"] > spec["max"]:
                raise ValueError(f"{name}.min exceeds max")
        if spec.keys() - allowed:
            raise ValueError(f"unknown constraint for {name}")
        if type(spec.get("required", True)) is not bool:
            raise ValueError(f"{name}.required must be a boolean")
        _integer(spec.get("priority", 100), f"{name}.priority")
        if "prompt" in spec:
            _text(spec["prompt"], f"{name}.prompt")
        if "choices" in spec:
            choices = spec["choices"]
            if not isinstance(choices, list) or not choices:
                raise ValueError(f"{name}.choices must be a nonempty list")
            for value in choices:
                _validate_value(name, spec, value)
            if len(set(choices)) != len(choices):
                raise ValueError(f"duplicate choices for {name}")


class SlotFiller:
    """Stage atomic patches over the last explicitly confirmed values."""

    def __init__(self, schema: dict | None = None):
        schema = booking_schema() if schema is None else schema
        validate_schema(schema)
        self._specs = deepcopy(schema["slots"])
        self._required = sorted(
            (name for name, spec in self._specs.items() if spec.get("required", True)),
            key=lambda name: self._specs[name].get("priority", 100),
        )
        self._confirmed: dict[str, str | int] = {}
        self._pending: dict[str, str | int] = {}

    def update(self, values: dict) -> None:
        if not isinstance(values, dict) or not values:
            raise ValueError("values must be a nonempty slot object")
        for name, value in values.items():
            if name not in self._specs:
                raise ValueError(f"unknown slot {name}")
            spec = self._specs[name]
            _validate_value(name, spec, value)
            if "choices" in spec and value not in spec["choices"]:
                raise ValueError(f"{name} is not an allowed choice")
        self._pending.update(values)

    def confirm(self) -> None:
        if not self._pending or self.missing():
            raise ValueError("confirmation requires a pending proposal with all required slots")
        self._confirmed.update(self._pending)
        self._pending.clear()

    def reject(self) -> None:
        if not self._pending:
            raise ValueError("no pending proposal to reject")
        self._pending.clear()

    def missing(self) -> list[str]:
        return [k for k in self._required if k not in self._pending and k not in self._confirmed]

    def next_prompt(self) -> str | None:
        missing = self.missing()
        if missing:
            name = missing[0]
            return self._specs[name].get("prompt", f"Please provide {name}.")
        if self._pending:
            return "Please confirm these details."
        return None

    def snapshot(self) -> dict:
        return {
            "values": self._confirmed | self._pending,
            "confirmed": self._confirmed.copy(),
            "pending": self._pending.copy(),
            "missing": self.missing(),
            "next_prompt": self.next_prompt(),
            "complete": bool(self._confirmed) and not self._pending,
        }


_PLAYBACK = {"greeting", "speaking"}
_DIALOGUE = {"listening", "thinking"}
_ACTIVE = _PLAYBACK | _DIALOGUE
_LIVE = _ACTIVE | {"ringing", "hold", "wrapup"}

# External events only. Interruption and watchdog edges are private to the FSM.
_EVENTS = {
    "ring": ({"idle"}, "ringing"),
    "answer": ({"ringing"}, "greeting"),
    "playback_end": (_PLAYBACK, "listening"),
    "speech": ({"listening"}, None),
    "silence": ({"listening"}, None),
    "response": ({"thinking"}, "speaking"),
    "overlap": (_PLAYBACK, None),
    "transcript": (_DIALOGUE, None),
    "slots": (_DIALOGUE, None),
    "confirm": (_DIALOGUE, None),
    "reject": (_DIALOGUE, None),
    "hold": (_ACTIVE, "hold"),
    "resume": ({"hold"}, "listening"),
    "wrapup": (_ACTIVE | {"hold"}, "wrapup"),
    "hangup": (_LIVE, "ended"),
    "tick": (_LIVE, None),
}
_FIELDS = {"overlap": {"duration_ms", "rms"}, "transcript": {"text"}, "slots": {"values"}}


def _percentiles(values: Iterable[int | float]) -> dict:
    """Nearest rank, with nulls for missing observations."""
    ordered = sorted(values)
    return {
        f"p{p}": ordered[(len(ordered) * p - 1) // 100] if ordered else None
        for p in (50, 95)
    }


class DialogueFSM:
    """One synchronous call. Only process() advances the clock, including on ticks."""

    def __init__(self, *, config: Config = Config(), schema: dict | None = None):
        self.config = config
        self._slots = SlotFiller(schema)
        self._state = "idle"
        self._now_ms = self._entered_ms = 0
        self._speech_start_ms: int | None = None
        self._silence_start_ms: int | None = None
        self._overlap_end_ms: int | None = None
        self._loud_ms = 0
        self._transitions: list[dict] = []
        self._turns: list[dict] = []
        self._transcripts: list[dict] = []
        self._slot_history: list[dict] = []
        self._barge_ins = 0

    @property
    def state(self) -> str:
        return self._state

    @property
    def now_ms(self) -> int:
        return self._now_ms

    @property
    def slots(self) -> dict:
        return self._slots.snapshot()

    def _deadline(self) -> tuple[int, str] | None:
        if self.state != "listening":
            return None
        if self._speech_start_ms is None:
            return self._entered_ms + self.config.no_speech_ms, "no_speech_timeout"
        limit = self._speech_start_ms + self.config.max_turn_ms
        if self._silence_start_ms is not None:
            endpoint = self._silence_start_ms + self.config.silence_ms
            if endpoint < limit:
                return endpoint, "silence_endpoint"
        return limit, "max_turn"

    @property
    def next_deadline_ms(self) -> int | None:
        """Schedule a tick here if no external input arrives sooner."""
        deadline = self._deadline()
        return deadline[0] if deadline else None

    def _move(self, target: str, at: int, reason: str) -> None:
        self._transitions.append({
            "timestamp_ms": at, "from": self.state, "to": target, "reason": reason,
        })
        self._state, self._entered_ms = target, at
        if target == "listening":
            self._speech_start_ms = self._silence_start_ms = None
        elif target in _PLAYBACK:
            self._loud_ms = 0
            self._overlap_end_ms = None
        elif target == "thinking":
            self._turns.append({
                "start_ms": self._speech_start_ms,
                "speech_end_ms": at if self._silence_start_ms is None else self._silence_start_ms,
                "endpoint_ms": at,
                "first_response_ms": None,
            })

    def _overlap(self, at: int, duration: int, rms: float) -> None:
        _integer(duration, "duration_ms", 1)
        if type(rms) not in (int, float) or not 0 <= rms <= 1:
            raise ValueError("rms must be in [0, 1]")
        start = at - duration
        if start < 0 or (self._overlap_end_ms is not None and start < self._overlap_end_ms):
            raise ValueError("overlap packets must be nonnegative and non-overlapping")
        # Never credit a gap, a quiet packet or audio before this playback began.
        if start != self._overlap_end_ms:
            self._loud_ms = 0
        self._overlap_end_ms = at
        if rms < self.config.barge_in_rms:
            self._loud_ms = 0
            return
        self._loud_ms += at - max(start, self._entered_ms)
        if self._loud_ms >= self.config.barge_in_ms:
            self._barge_ins += 1
            self._move("interrupted", at, "barge_in")
            self._move("listening", at, "caller_turn")
            self._speech_start_ms = at

    def process(self, event: dict) -> list[dict]:
        """Accept a timestamped event and return all transitions it caused in order."""
        if not isinstance(event, dict):
            raise ValueError("expected an event object")
        at, kind = event.get("timestamp_ms"), event.get("type")
        _integer(at, "timestamp_ms", self.now_ms)
        if not isinstance(kind, str) or kind not in _EVENTS:
            raise ValueError(f"unknown event type {kind!r}")
        if event.keys() - {"type", "timestamp_ms"} != _FIELDS.get(kind, set()):
            raise ValueError(f"unexpected or missing fields for {kind}")

        # Check legality in the state at delivery, before committing either edge.
        # A deadline leaves listening, so at most one can fire per input.
        deadline = self._deadline()
        due = deadline if deadline and deadline[0] <= at else None
        state = self.state
        if due:
            state = "wrapup" if due[1] == "no_speech_timeout" else "thinking"
        sources, target = _EVENTS[kind]
        if state not in sources:
            raise ValueError(f"illegal event {kind} in {state}")

        if kind == "transcript":
            _text(event["text"], "text")
        elif kind == "slots":
            self._slots.update(event["values"])
        elif kind == "confirm":
            self._slots.confirm()
        elif kind == "reject":
            self._slots.reject()

        offset = len(self._transitions)
        if due:
            self._move(state, *due)
        if kind == "speech":
            if self._speech_start_ms is None:
                self._speech_start_ms = at
            self._silence_start_ms = None
        elif kind == "silence":
            if self._speech_start_ms is not None and self._silence_start_ms is None:
                self._silence_start_ms = at
        elif kind == "overlap":
            self._overlap(at, event["duration_ms"], event["rms"])
        elif kind == "response":
            turn = self._turns[-1]
            turn["first_response_ms"] = at - turn["speech_end_ms"]
        elif kind == "transcript":
            self._transcripts.append({"timestamp_ms": at, "text": event["text"]})
        elif kind in ("slots", "confirm", "reject"):
            self._slot_history.append({"timestamp_ms": at, "type": kind, **self.slots})
        if target:
            self._move(target, at, kind)
        self._now_ms = at
        return [row.copy() for row in self._transitions[offset:]]

    @property
    def response_times_ms(self) -> list[int]:
        return [t["first_response_ms"] for t in self._turns if t["first_response_ms"] is not None]

    def summary(self) -> dict:
        slots = self.slots
        return {
            "state": self.state,
            "timestamp_ms": self.now_ms,
            "completed": self.state == "ended" and slots["complete"],
            "turn_count": len(self._turns),
            "first_response_ms": _percentiles(self.response_times_ms),
            "barge_ins": self._barge_ins,
            "slots": slots,
        }

    def report(self) -> dict:
        return {
            **self.summary(),
            "transitions": deepcopy(self._transitions),
            "turns": deepcopy(self._turns),
            "transcripts": deepcopy(self._transcripts),
            "slot_history": deepcopy(self._slot_history),
        }


def _unique_keys(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def replay(
    events: Iterable[str | dict], *, config: Config = Config(), schema: dict | None = None
) -> DialogueFSM:
    """Replay one call from JSONL lines or decoded events, leaving partial calls open."""
    call = DialogueFSM(config=config, schema=schema)
    for number, event in enumerate(events, 1):
        try:
            if isinstance(event, str):
                if not event.strip():
                    continue
                event = json.loads(event, object_pairs_hook=_unique_keys)
            call.process(event)
        except ValueError as exc:
            raise ValueError(f"line {number}: {exc}") from exc
    if call.state == "idle":
        raise ValueError("empty event stream")
    return call


def _simulate_call(rng: random.Random) -> Iterator[dict]:
    """Three turns for name, reservation details and explicit confirmation."""
    yield {"type": "ring", "timestamp_ms": 0}
    at = rng.randint(100, 800)
    yield {"type": "answer", "timestamp_ms": at}
    party = rng.randint(1, 8)
    turns = (
        ("我是小林。", {"caller_name": "小林"}),
        (f"Table for {party} at seven on May 1st.", {
            "party_size": party, "date_str": "2030-05-01", "time_slot": "19:00",
        }),
        ("确认。", None),
    )
    for text, values in turns:
        at += rng.randint(250, 700)
        if rng.random() < 0.25:
            yield {"type": "overlap", "timestamp_ms": at, "duration_ms": 200, "rms": 0.2}
        else:
            yield {"type": "playback_end", "timestamp_ms": at}
            at += rng.randint(100, 600)
            yield {"type": "speech", "timestamp_ms": at}
        at += rng.randint(300, 1800)
        yield {"type": "silence", "timestamp_ms": at}
        yield {"type": "transcript", "timestamp_ms": at, "text": text}
        at += Config.silence_ms
        if values:
            yield {"type": "slots", "timestamp_ms": at, "values": values}
        else:
            yield {"type": "confirm", "timestamp_ms": at}
        at += rng.randint(50, 500)
        yield {"type": "response", "timestamp_ms": at}
    yield {"type": "wrapup", "timestamp_ms": at + 500}
    yield {"type": "hangup", "timestamp_ms": at + 600}


def benchmark(calls: int = 500, seed: int = 42) -> dict:
    """Separate elapsed processing time from synthetic caller-to-agent latency."""
    _integer(calls, "calls", 1)
    rng = random.Random(seed)
    processing_ms = []
    responses = []
    completed = barge_ins = turns = 0
    start = perf_counter_ns()
    for _ in range(calls):
        before = perf_counter_ns()
        call = replay(_simulate_call(rng))
        summary = call.summary()
        processing_ms.append((perf_counter_ns() - before) / 1_000_000)
        completed += summary["completed"]
        barge_ins += summary["barge_ins"]
        turns += summary["turn_count"]
        responses.extend(call.response_times_ms)
    elapsed_ns = max(1, perf_counter_ns() - start)
    return {
        "calls": calls, "seed": seed, "completed_calls": completed, "failures": calls - completed,
        "turn_count": turns, "barge_ins": barge_ins,
        "calls_per_second": round(calls * 1e9 / elapsed_ns, 2),
        "processing_ms": _percentiles(processing_ms),
        "first_response_ms": _percentiles(responses),
    }


def _load_schema(path: str | None) -> dict:
    if path is None:
        return booking_schema()
    data = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    schema = json.loads(data, object_pairs_hook=_unique_keys)
    if not isinstance(schema, dict):
        raise ValueError("schema must be an object")
    return schema


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    defaults = asdict(Config())
    for name, help_text in (("replay", "full call timeline"), ("summary", "compact telemetry")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("events", nargs="?", default="-", help="JSONL file (default stdin)")
        command.add_argument("--schema", help="task schema JSON file (default booking)")
        for field, default in defaults.items():
            command.add_argument("--" + field.replace("_", "-"), type=type(default),
                                 default=default, help=f"default {default}")
    validate = sub.add_parser("validate-schema", help="check a task schema")
    validate.add_argument("schema", nargs="?", help="JSON file or - for stdin (default booking)")
    bench = sub.add_parser("benchmark", help="measure simulated multi-turn calls")
    bench.add_argument("--calls", type=int, default=500)
    bench.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)

    try:
        if args.command == "benchmark":
            result = benchmark(args.calls, args.seed)
        elif args.command == "validate-schema":
            schema = _load_schema(args.schema)
            validate_schema(schema)
            result = {"valid": True, "slots": list(schema["slots"])}
        else:
            if args.events == args.schema == "-":
                parser.error("only one input can read from stdin")
            schema = _load_schema(args.schema)
            config = Config(**{k: getattr(args, k) for k in defaults})
            if args.events == "-":
                call = replay(sys.stdin, schema=schema, config=config)
            else:
                with open(args.events, encoding="utf-8") as stream:
                    call = replay(stream, schema=schema, config=config)
            result = call.report() if args.command == "replay" else call.summary()
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return 1 if result.get("failures") else 0


if __name__ == "__main__":
    raise SystemExit(main())
