"""Offline call-script simulation and stratified A/B experiments for Python 3.10+."""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import Counter
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from statistics import NormalDist
from typing import Any, TypedDict, cast


OUTCOMES = (
    "converted", "rejected", "voicemail", "escalated_human", "dropped", "timeout",
)

# Canonical order also breaks ties when allocating a fractional number of calls.
DEFAULT_WEIGHTS = {
    "normal_accept": 30,
    "polite_reject": 17,
    "hard_reject": 6,
    "barge_in_interrupt": 7,
    "silence_timeout": 6,
    "human_transfer_request": 5,
    "voicemail_detected": 8,
    "background_noise_reprompt": 4,
    "objection_price": 6,
    "objection_timing": 5,
    "callback_scheduled": 4,
    "carrier_drop": 2,
}
SCENARIOS = tuple(DEFAULT_WEIGHTS)
REPLIES = {
    "normal_accept": "Yes, that works for me.",
    "polite_reject": "No thanks, I'll pass.",
    "hard_reject": "Stop. Don't call me again.",
    "barge_in_interrupt": "Wait, what is this about?",
    "silence_timeout": "[No speech for five seconds]",
    "human_transfer_request": "Can I speak with a person?",
    "voicemail_detected": "[Recorded greeting and beep]",
    "background_noise_reprompt": "[Traffic obscures the reply]",
    "objection_price": "That sounds expensive. What does it cost?",
    "objection_timing": "I'm in a meeting right now.",
    "callback_scheduled": "Yes, please call me tomorrow afternoon.",
    "carrier_drop": "[Connection lost]",
}
SYSTEM_EVENTS = {
    "silence_timeout", "voicemail_detected", "background_noise_reprompt", "carrier_drop",
}
SAMPLE_NAMES = ("booking_v1", "booking_v2")
Weights = dict[str, float]


class State(TypedDict, total=False):
    prompt: str
    transitions: dict[str, str]
    fallback: str
    max_retries: int
    recovery_ms: int
    responses: Weights
    response_probabilities: Weights
    outcome: str


class Script(TypedDict):
    name: str
    start: str
    states: dict[str, State]


class CallResult(TypedDict):
    scenario: str
    seed: int
    transcript: list[dict[str, Any]]
    turn_count: int
    retry_count: int
    interrupt_recovery_ms: float | None
    terminal_state: str
    outcome: str


def sample_script(name: str = "booking_v1") -> Script:
    """Return a fresh, editable JSON-compatible booking script."""
    if name not in SAMPLE_NAMES:
        raise ValueError(f"unknown sample script: {name}")
    revised = name == "booking_v2"
    return {
        "name": name,
        "start": "offer",
        "states": {
            "offer": {
                "prompt": (
                    "Hi, this is the automated booking desk. Want a free intro visit?"
                    if revised else
                    "Hello, this is the automated booking desk. May I book an introductory visit?"
                ),
                "transitions": {
                    "normal_accept": "booked",
                    "polite_reject": "declined",
                    "hard_reject": "declined",
                    "barge_in_interrupt": "clarify",
                    "silence_timeout": "offer",
                    "human_transfer_request": "transfer",
                    "voicemail_detected": "machine",
                    "background_noise_reprompt": "offer",
                    "objection_price": "price",
                    "objection_timing": "timing",
                    "callback_scheduled": "callback",
                    "carrier_drop": "lost",
                },
                "fallback": "no_answer",
                "max_retries": 2,
                "recovery_ms": 260 if revised else 640,
            },
            "clarify": {
                "prompt": "It's a ten-minute introduction to our service. Would you like a slot?",
                "transitions": {"normal_accept": "booked"},
                "fallback": "declined",
            },
            "price": {
                "prompt": (
                    "The first visit is free with no commitment. Shall I reserve a place?"
                    if revised else
                    "We discuss fees at the visit. Would you still like to book?"
                ),
                "responses": (
                    {"normal_accept": 65, "polite_reject": 35} if revised else
                    {"normal_accept": 20, "polite_reject": 80}
                ),
                "transitions": {"normal_accept": "booked", "polite_reject": "declined"},
                "fallback": "declined",
            },
            "timing": {
                "prompt": (
                    "Would a call tomorrow afternoon work better?" if revised else
                    "Could we finish the booking now?"
                ),
                "responses": (
                    {"callback_scheduled": 70, "polite_reject": 30} if revised else
                    {"normal_accept": 10, "polite_reject": 90}
                ),
                "transitions": {
                    "normal_accept": "booked", "callback_scheduled": "callback",
                    "polite_reject": "declined",
                },
                "fallback": "declined",
            },
            "booked": {"outcome": "converted", "prompt": "Your visit is booked. Thank you!"},
            "callback": {"outcome": "converted", "prompt": "We'll call tomorrow afternoon."},
            "declined": {"outcome": "rejected", "prompt": "Understood. Goodbye."},
            "transfer": {"outcome": "escalated_human", "prompt": "Connecting you now."},
            "machine": {"outcome": "voicemail"},
            "lost": {"outcome": "dropped"},
            "no_answer": {"outcome": "timeout"},
        },
    }


class ScriptValidationError(ValueError):
    """One or more actionable script diagnostics."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _finite(value: object) -> bool:
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def _check_weights(weights: Weights, location: str, *, probabilities: bool = False) -> None:
    if not isinstance(weights, dict) or not weights:
        raise ValueError(f"{location}: expected a nonempty object of event weights")
    for event, weight in weights.items():
        if event not in SCENARIOS:
            raise ValueError(f"{location}: unknown event {event!r}")
        if not _finite(weight) or weight < 0:
            raise ValueError(f"{location}.{event}: expected a finite nonnegative weight")
        if probabilities and weight > 1:
            raise ValueError(f"{location}.{event}: probability exceeds 1")
    if probabilities:
        total = math.fsum(weights.values())
        if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-12):
            raise ValueError(f"{location}: probabilities must sum to 1 (got {total})")
        return
    total = sum(weights.values())
    if not _finite(total) or total <= 0:
        raise ValueError(f"{location}: weights must have a finite positive sum")


def _check_graph(start: str, states: dict[str, State]) -> list[str]:
    """Check structural reachability and the graph left after all caps are spent."""
    edges = {}
    residual = {}
    for name, state in states.items():
        if "outcome" in state:
            edges[name] = residual[name] = ()
        else:
            fallback = (state["fallback"],)
            edges[name] = (*state["transitions"].values(), *fallback)
            residual[name] = fallback if "max_retries" in state else edges[name]

    pending = [start]
    reached = set()
    while pending:
        name = pending.pop()
        if name not in reached:
            reached.add(name)
            pending.extend(edges[name])
    errors = [f"unreachable state: {name}" for name in states if name not in reached]
    # A capped state can still be entered indefinitely via its fallback. Keeping
    # those edges catches cycles that simply divert from one spent cap to another.
    try:
        TopologicalSorter(residual).prepare()
    except CycleError as exc:
        cycle = " -> ".join(reversed(exc.args[1]))
        errors.append(f"unbounded cycle: {cycle}. Check max_retries and fallback paths")
    return errors


def validate_script(script: object) -> Script:
    """Validate a decoded JSON object. Return it unchanged or raise ScriptValidationError."""
    if not isinstance(script, dict):
        raise ScriptValidationError(["script must be a JSON object"])
    errors = []
    for field in script.keys() - {"name", "start", "states"}:
        errors.append(f"unknown script field: {field}")
    if not _text(script.get("name")):
        errors.append("name must be a nonempty string")
    states = script.get("states")
    if not isinstance(states, dict) or not states:
        raise ScriptValidationError(errors + ["states must be a nonempty object"])
    start = script.get("start")
    if not _text(start) or start not in states:
        errors.append("start must name an existing state")

    for name, state in states.items():
        if not _text(name) or not isinstance(state, dict):
            errors.append(f"state {name!r} needs a nonempty string name and an object")
            continue
        if "outcome" in state:
            if state["outcome"] not in OUTCOMES:
                errors.append(f"{name}: invalid terminal outcome {state['outcome']!r}")
            if name == start:
                errors.append("start must be a non-terminal state")
            if "prompt" in state and not _text(state["prompt"]):
                errors.append(f"{name}: closing prompt must be a nonempty string")
            for field in state.keys() - {"outcome", "prompt"}:
                errors.append(f"{name}: terminal state cannot have field {field}")
            continue

        for field in state.keys() - State.__annotations__.keys():
            errors.append(f"{name}: unknown field {field}")
        if not _text(state.get("prompt")):
            errors.append(f"{name}: prompt must be a nonempty string")
        fallback = state.get("fallback")
        if not _text(fallback) or fallback not in states:
            errors.append(f"{name}: missing or unknown fallback state {fallback!r}")
        for key, minimum in (("max_retries", 0), ("recovery_ms", 1)):
            if key in state and (type(state[key]) is not int or state[key] < minimum):
                errors.append(f"{name}: {key} must be an integer >= {minimum}")
        transitions = state.get("transitions")
        if not isinstance(transitions, dict) or not transitions:
            errors.append(f"{name}: dead-end non-terminal needs a nonempty transitions object")
        else:
            for event, target in transitions.items():
                if event not in SCENARIOS:
                    errors.append(f"{name}: unknown event {event!r}")
                if not _text(target) or target not in states:
                    errors.append(f"{name}.{event}: unknown target {target!r}")
        if "responses" in state and "response_probabilities" in state:
            errors.append(f"{name}: choose either responses or response_probabilities")
        elif "responses" in state or "response_probabilities" in state:
            field = "responses" if "responses" in state else "response_probabilities"
            try:
                _check_weights(state[field], f"{name}.{field}", probabilities=field == "response_probabilities")
            except ValueError as exc:
                errors.append(str(exc))

    if not errors:
        errors.extend(_check_graph(start, states))
    if errors:
        raise ScriptValidationError(errors)
    return cast(Script, script)


def _proportion(successes: int, total: int) -> float:
    if type(total) is not int or total <= 0:
        raise ValueError("total must be a positive integer")
    if type(successes) is not int or not 0 <= successes <= total:
        raise ValueError("successes must be an integer between zero and total")
    return successes / total


def wilson_ci(successes: int, total: int) -> tuple[float, float]:
    """Two-sided 95% Wilson score interval without continuity correction."""
    p = _proportion(successes, total)
    z = NormalDist().inv_cdf(0.975)
    denominator = 1 + z**2 / total
    center = (p + z**2 / (2 * total)) / denominator
    radius = z * math.sqrt((p * (1 - p) + z**2 / (4 * total)) / total) / denominator
    return (0.0 if successes == 0 else center - radius,
            1.0 if successes == total else center + radius)


def two_proportion_z_test(
    successes_a: int, n_a: int, successes_b: int, n_b: int
) -> dict[str, float | bool]:
    """Pooled, two-sided test. A positive z means the rate is higher in B."""
    a = _proportion(successes_a, n_a)
    b = _proportion(successes_b, n_b)
    successes = successes_a + successes_b
    total = n_a + n_b
    pooled = successes / total
    se = math.sqrt(pooled * (1 - pooled) * (1 / n_a + 1 / n_b))
    z = (b - a) / se if se else 0.0
    p_value = math.erfc(abs(z) / math.sqrt(2))
    return {
        "z": z,
        "p_value": p_value,
        "significant": p_value < 0.05,
        "normal_approximation_ok": min(n_a, n_b) * min(successes, total - successes) >= 5 * total,
    }


def recommended_sample_size(
    baseline_rate: float, target_rate: float, *, alpha: float = 0.05, power: float = 0.8
) -> int:
    """Approximate calls per arm for two independent, equally sized groups."""
    for rate in (baseline_rate, target_rate):
        if not _finite(rate) or not 0 <= rate <= 1:
            raise ValueError("baseline and target rates must be between 0 and 1")
    if baseline_rate == target_rate:
        raise ValueError("baseline and target rates must differ")
    if not _finite(alpha) or not 0 < alpha < 1:
        raise ValueError("alpha must be between 0 and 1 (exclusive)")
    if not _finite(power) or not 0.5 < power < 1:
        raise ValueError("power must be between 0.5 and 1 (exclusive)")
    normal = NormalDist()
    mean = (baseline_rate + target_rate) / 2
    null_term = -normal.inv_cdf(alpha / 2) * math.sqrt(2 * mean * (1 - mean))
    alternative_term = normal.inv_cdf(power) * math.sqrt(
        baseline_rate * (1 - baseline_rate) + target_rate * (1 - target_rate)
    )
    return math.ceil(((null_term + alternative_term) / (target_rate - baseline_rate)) ** 2)


def _next_event(state: State, scenario: str, rng: random.Random) -> str:
    weights = state.get("response_probabilities", state.get("responses"))
    if weights is not None:
        events = [event for event in SCENARIOS if event in weights]
        return rng.choices(events, weights=[weights[e] for e in events])[0]
    # Silence persists, while a single noisy or interrupted reply can recover.
    return "silence_timeout" if scenario == "silence_timeout" else "normal_accept"


def _simulate(script: Script, scenario: str, seed: int) -> CallResult:
    """Walk a validated graph. Retry budgets belong to individual states for the whole call."""
    rng = random.Random(seed)
    states = script["states"]
    current = script["start"]
    visits: Counter[str] = Counter()
    transcript = []
    recoveries = []
    now = turns = retries = 0

    while "outcome" not in states[current]:
        state = states[current]
        prompt = state["prompt"]
        retry = visits[current] > 0
        retries += int(retry)
        visits[current] += 1
        turns += 1
        event = scenario if turns == 1 else _next_event(state, scenario, rng)
        duration = max(600, len(prompt.split()) * rng.randint(280, 380))
        interrupted = event in ("barge_in_interrupt", "carrier_drop", "voicemail_detected")
        transcript.append({
            "at_ms": now, "state": current, "role": "agent", "text": prompt,
            "retry": retry, "interrupted": interrupted,
        })
        if interrupted:
            now += rng.randint(120, duration - 100)
        else:
            now += duration + (5000 if event == "silence_timeout" else rng.randint(250, 900))

        fallback = event not in state["transitions"]
        target = state["transitions"].get(event, state["fallback"])
        exhausted = []
        while "max_retries" in states[target] and visits[target] > states[target]["max_retries"]:
            exhausted.append(target)
            target = states[target]["fallback"]

        reply = {
            "at_ms": now, "state": current,
            "role": "system" if event in SYSTEM_EVENTS else "caller",
            "event": event, "text": REPLIES[event], "next_state": target,
            "fallback": fallback, "exhausted": exhausted,
        }
        transcript.append(reply)
        if event == "barge_in_interrupt" and "prompt" in states[target]:
            nominal = state.get("recovery_ms", 500)
            delay = rng.randint(max(1, nominal * 4 // 5), nominal * 6 // 5)
            reply["interrupt_recovery_ms"] = delay
            recoveries.append(delay)
            now += delay
        else:
            now += rng.randint(300, 850)
        current = target

    terminal = states[current]
    if "prompt" in terminal:
        transcript.append({
            "at_ms": now, "state": current, "role": "agent", "text": terminal["prompt"],
        })
    return {
        "scenario": scenario,
        "seed": seed,
        "transcript": transcript,
        "turn_count": turns,
        "retry_count": retries,
        "interrupt_recovery_ms": sum(recoveries) / len(recoveries) if recoveries else None,
        "terminal_state": current,
        "outcome": terminal["outcome"],
    }


def simulate_call(script: Script, scenario: str, seed: int = 42) -> CallResult:
    """Force the initial event and use the script's response model thereafter."""
    validate_script(script)
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario: {scenario!r}")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    return _simulate(script, scenario, seed)


def _check_batch(calls: int, seed: int, scenario_weights: Weights | None, minimum: int) -> Weights:
    if type(calls) is not int or calls < minimum:
        raise ValueError(f"calls must be an integer >= {minimum}")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    weights = DEFAULT_WEIGHTS if scenario_weights is None else scenario_weights
    _check_weights(weights, "scenario_weights")
    return weights


def _allocate(calls: int, weights: Weights) -> dict[str, int]:
    """Largest-remainder allocation, using exact decimal ratios for tie breaking."""
    values = {s: Fraction(str(weights.get(s, 0))) for s in SCENARIOS}
    total = sum(values.values())
    quotas = {s: calls * value / total for s, value in values.items()}
    counts = {s: math.floor(quota) for s, quota in quotas.items()}
    order = sorted(SCENARIOS, key=lambda s: quotas[s] - counts[s], reverse=True)
    for scenario in order[:calls - sum(counts.values())]:
        counts[scenario] += 1
    return counts


def _run_group(
    script: Script, calls: int, seed: int, weights: Weights,
    *, records: list[CallResult] | None = None,
) -> dict[str, Any]:
    rng = random.Random(seed)
    counts = _allocate(calls, weights)
    schedule = [s for s, count in counts.items() for _ in range(count)]
    rng.shuffle(schedule)
    outcomes = dict.fromkeys(OUTCOMES, 0)
    turns = recovery_total = recovery_count = 0
    for scenario in schedule:
        call = _simulate(script, scenario, rng.getrandbits(64))
        if records is not None:
            records.append(call)
        outcomes[call["outcome"]] += 1
        turns += call["turn_count"]
        for entry in call["transcript"]:
            if "interrupt_recovery_ms" in entry:
                recovery_total += entry["interrupt_recovery_ms"]
                recovery_count += 1
    return {
        "script": script["name"],
        "seed": seed,
        "calls": calls,
        "scenario_counts": counts,
        "outcome_counts": outcomes,
        "conversion_rate": outcomes["converted"] / calls,
        "rejection_rate": outcomes["rejected"] / calls,
        "escalation_rate": outcomes["escalated_human"] / calls,
        "voicemail_rate": outcomes["voicemail"] / calls,
        "avg_turn_count": turns / calls,
        "recovered_interrupts": recovery_count,
        "avg_interrupt_recovery_ms": recovery_total / recovery_count if recovery_count else None,
        "conversion_ci_95": list(wilson_ci(outcomes["converted"], calls)),
    }


def simulate_calls(
    script: Script, calls: int = 500, seed: int = 42, scenario_weights: Weights | None = None
) -> dict[str, Any]:
    """Return a JSON-compatible summary and all call records, including replay seeds."""
    validate_script(script)
    weights = _check_batch(calls, seed, scenario_weights, 1)
    records: list[CallResult] = []
    summary = _run_group(script, calls, seed, weights, records=records)
    return {"summary": summary, "calls": records}


def run_ab_test(
    script_a: Script, script_b: Script, calls: int = 1000, seed: int = 42,
    scenario_weights: Weights | None = None, *,
    baseline_rate: float = 0.30, target_rate: float = 0.35,
) -> dict[str, Any]:
    """Split a total call budget between arms with independent random streams."""
    validate_script(script_a)
    validate_script(script_b)
    weights = _check_batch(calls, seed, scenario_weights, 2)
    per_arm = recommended_sample_size(baseline_rate, target_rate)
    rng = random.Random(seed)
    n_b = calls // 2
    n_a = calls - n_b
    a = _run_group(script_a, n_a, rng.getrandbits(64), weights)
    b = _run_group(script_b, n_b, rng.getrandbits(64), weights)
    test = two_proportion_z_test(
        a["outcome_counts"]["converted"], n_a, b["outcome_counts"]["converted"], n_b
    )
    return {
        "calls": calls,
        "seed": seed,
        "a": a,
        "b": b,
        "conversion_difference": b["conversion_rate"] - a["conversion_rate"],
        "z_test": test,
        "sample_size": {
            "baseline_rate": baseline_rate, "target_rate": target_rate,
            "alpha": 0.05, "power": 0.8, "per_arm": per_arm, "total": per_arm * 2,
        },
    }


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_object)


def load_script(source: str | Path) -> Script:
    """Read and validate a UTF-8 file or a built-in script name."""
    raw = sample_script(source) if source in SAMPLE_NAMES else _read_json(source)
    return validate_script(raw)


def _latency(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f} ms"


def _summary_text(summary: dict[str, Any]) -> str:
    low, high = summary["conversion_ci_95"]
    return "\n".join([
        f"{summary['script']} — {summary['calls']} calls (seed {summary['seed']})",
        f"Conversion {summary['conversion_rate']:.2%} (Wilson 95% CI {low:.2%} to {high:.2%})",
        f"Rejection {summary['rejection_rate']:.2%} | Escalation {summary['escalation_rate']:.2%} "
        f"| Voicemail {summary['voicemail_rate']:.2%}",
        f"Mean turns {summary['avg_turn_count']:.2f} | "
        f"Mean interrupt recovery {_latency(summary['avg_interrupt_recovery_ms'])}",
    ])


def render_markdown(report: dict[str, Any]) -> str:
    """Render an A/B report with the same denominators and sign convention as JSON."""
    a, b = report["a"], report["b"]
    test, plan = report["z_test"], report["sample_size"]

    def label(arm: dict[str, Any]) -> str:
        return " ".join(arm["script"].splitlines()).replace("|", r"\|")

    def interval(arm: dict[str, Any]) -> str:
        low, high = arm["conversion_ci_95"]
        return f"{low:.2%} to {high:.2%}"

    rows = [
        "# Call script A/B experiment", "",
        f"{report['calls']} synthetic calls · seed {report['seed']}", "",
        f"| Metric | A · {label(a)} | B · {label(b)} |",
        "|:--|--:|--:|",
        f"| Calls | {a['calls']} | {b['calls']} |",
        f"| Conversions | {a['outcome_counts']['converted']} | {b['outcome_counts']['converted']} |",
        f"| Conversion rate | {a['conversion_rate']:.2%} | {b['conversion_rate']:.2%} |",
        f"| Wilson 95% CI | {interval(a)} | {interval(b)} |",
        f"| Rejection rate | {a['rejection_rate']:.2%} | {b['rejection_rate']:.2%} |",
        f"| Escalation rate | {a['escalation_rate']:.2%} | {b['escalation_rate']:.2%} |",
        f"| Voicemail rate | {a['voicemail_rate']:.2%} | {b['voicemail_rate']:.2%} |",
        f"| Mean turns | {a['avg_turn_count']:.2f} | {b['avg_turn_count']:.2f} |",
        f"| Recovered interrupts | {a['recovered_interrupts']} | {b['recovered_interrupts']} |",
        f"| Mean interrupt recovery | {_latency(a['avg_interrupt_recovery_ms'])} "
        f"| {_latency(b['avg_interrupt_recovery_ms'])} |",
        "", "## Conversion comparison", "",
        f"B minus A is **{report['conversion_difference'] * 100:+.2f} percentage points**.",
        f"The two-sided pooled z-test gives z = {test['z']:.4f} and p = {test['p_value']:.6g}.",
    ]
    if test["normal_approximation_ok"]:
        conclusion = "significant" if test["significant"] else "not significant"
        rows.append(f"The difference is {conclusion} at the 5% level.")
    else:
        rows.extend(["", "**Caution** — An expected count is below five. "
                     "The normal approximation is unreliable for assessing significance."])
    rows.extend([
        "", "## Sample size planning", "",
        f"Detecting a change from {plan['baseline_rate']:.2%} to {plan['target_rate']:.2%} "
        f"at {plan['power']:.0%} power and two-sided α = {plan['alpha']} requires about "
        f"**{plan['per_arm']} calls per arm** ({plan['total']} total).",
        "", "## Initial scenario counts", "",
        "| Scenario | A | B |", "|:--|--:|--:|",
    ])
    for scenario in SCENARIOS:
        rows.append(f"| {scenario} | {a['scenario_counts'][scenario]} | {b['scenario_counts'][scenario]} |")
    rows.extend([
        "", "The calculations use aggregate proportions and synthetic response assumptions. "
        "They do not measure real-world lift.",
    ])
    return "\n".join(rows)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate-script", help="check a script and its graph")
    simulate = commands.add_parser("simulate", help="simulate a stratified batch of calls")
    ab = commands.add_parser("ab-test", help="compare two scripts")
    source = "UTF-8 JSON path or built-in booking_v1 / booking_v2"
    for sub in (validate, simulate):
        sub.add_argument("--script", default="booking_v1", help=source)
        sub.add_argument("--json", action="store_true", help="emit JSON on stdout")
    for sub, default in ((simulate, 500), (ab, 1000)):
        sub.add_argument("--calls", type=int, default=default, help=f"total calls (default {default})")
        sub.add_argument("--seed", type=int, default=42)
        sub.add_argument("--weights", type=Path, help="JSON object of initial event weights")
    ab.add_argument("--script-a", default="booking_v1", help=source)
    ab.add_argument("--script-b", default="booking_v2", help=source)
    ab.add_argument("--format", choices=("json", "markdown"), default="markdown")
    ab.add_argument("--out", type=Path, help="write report to this file instead of stdout")
    ab.add_argument("--baseline-rate", type=float, default=0.30, help="planning baseline (0–1)")
    ab.add_argument("--target-rate", type=float, default=0.35, help="planning target (0–1)")
    return parser


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "validate-script":
            script = load_script(args.script)
            result = {"valid": True, "name": script["name"], "states": len(script["states"])}
            print(_json(result) if args.json else f"Valid script {script['name']} ({result['states']} states)")
            return 0

        weights = _read_json(args.weights) if args.weights else None
        if args.weights and weights is None:
            raise ValueError("weights file must contain a JSON object")
        if args.command == "simulate":
            script = load_script(args.script)
            if args.json:
                print(_json(simulate_calls(script, args.calls, args.seed, weights)))
            else:
                checked = _check_batch(args.calls, args.seed, weights, 1)
                print(_summary_text(_run_group(script, args.calls, args.seed, checked)))
            return 0

        report = run_ab_test(
            load_script(args.script_a), load_script(args.script_b), args.calls, args.seed,
            weights, baseline_rate=args.baseline_rate, target_rate=args.target_rate,
        )
        output = _json(report) if args.format == "json" else render_markdown(report)
        if args.out:
            args.out.write_text(output + "\n", encoding="utf-8")
        else:
            print(output)
        return 0
    except (ValueError, OSError) as exc:
        if args.command == "validate-script" and args.json:
            errors = exc.errors if isinstance(exc, ScriptValidationError) else [str(exc)]
            print(_json({"valid": False, "errors": errors}))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
