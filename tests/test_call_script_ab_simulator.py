"""Black-box, graph, statistical and CLI tests for call_script_ab_simulator."""

import json
import math
import random
import subprocess
import sys
from collections import Counter
from pathlib import Path
from statistics import mean
from time import perf_counter

import pytest

import call_script_ab_simulator as sim


def prompt(target="yes", fallback="no", **options):
    return {
        "prompt": "Can we schedule a visit?",
        "transitions": {"normal_accept": target},
        "fallback": fallback,
        **options,
    }


@pytest.fixture
def simple():
    return {
        "name": "short",
        "start": "ask",
        "states": {
            "ask": prompt(),
            "yes": {"outcome": "converted"},
            "no": {"outcome": "rejected"},
        },
    }


@pytest.fixture
def pair():
    return sim.sample_script("booking_v1"), sim.sample_script("booking_v2")


def test_valid_script_with_fallback_only_destination(simple):
    assert sim.validate_script(simple) == simple
    call = sim.simulate_call(simple, "hard_reject")
    assert call["outcome"] == "rejected"
    assert call["transcript"][1]["fallback"] is True


@pytest.mark.parametrize(("broken", "message"), [
    ([], "JSON object"),
    ({"name": "a", "start": "x", "states": {}}, "states"),
    ({"start": "x", "states": {"x": {"outcome": "timeout"}}}, "name"),
    ({"name": "a", "start": [], "states": {"x": 1}}, "start"),
    ({"name": "a", "start": "x", "states": {"x": {"outcome": "timeout"}}}, "non-terminal"),
])
def test_invalid_script_structure(broken, message):
    with pytest.raises(sim.ScriptValidationError, match=message):
        sim.validate_script(broken)


@pytest.mark.parametrize(("changes", "message"), [
    ({"prompt": "  "}, "prompt"),
    ({"transitions": {}}, "dead-end"),
    ({"transitions": None}, "dead-end"),
    ({"transitions": {"normal_accept": "absent"}}, "unknown target"),
    ({"transitions": {"normal_accept": []}}, "unknown target"),
    ({"transitions": {"accept": "yes"}}, "unknown event"),
    ({"fallback": "absent"}, "fallback"),
    ({"fallback": None}, "fallback"),
    ({"max_retries": True}, "max_retries"),
    ({"max_retries": -1}, "max_retries"),
    ({"max_retries": 0.5}, "max_retries"),
    ({"recovery_ms": 0}, "recovery_ms"),
    ({"responses": {"normal_accept": 0}}, "positive sum"),
    ({"responses": {"unknown": 1}}, "unknown event"),
    ({"responses": []}, "nonempty object"),
    ({"response_probabilities": {"normal_accept": 0}}, "sum to 1"),
    ({"response_probabilities": {"normal_accept": 1.01}}, "exceeds 1"),
    ({"response_probabilities": {"normal_accept": math.nan}}, "finite"),
    ({"response_probabilities": {"normal_accept": 1}, "responses": {"hard_reject": 1}},
     "choose either"),
    ({"max_retry": 3}, "unknown field"),
])
def test_invalid_live_state(simple, changes, message):
    simple["states"]["ask"].update(changes)
    with pytest.raises(sim.ScriptValidationError, match=message):
        sim.validate_script(simple)


def test_validator_reports_multiple_problems_and_prevents_simulation(simple):
    del simple["states"]["ask"]["fallback"]
    simple["states"]["yes"]["outcome"] = "maybe"
    simple["states"]["no"]["transitions"] = {}
    with pytest.raises(sim.ScriptValidationError) as caught:
        sim.simulate_call(simple, "normal_accept")
    assert len(caught.value.errors) == 3
    for expected in ("fallback", "invalid terminal outcome", "terminal state cannot"):
        assert expected in str(caught.value)


def test_unreachable_terminal_and_live_states(simple):
    simple["states"].update(ghost=prompt(), hidden={"outcome": "timeout"})
    with pytest.raises(sim.ScriptValidationError) as caught:
        sim.validate_script(simple)
    assert set(caught.value.errors) == {"unreachable state: ghost", "unreachable state: hidden"}


def test_uncapped_self_loop_even_with_terminal_exit(simple):
    simple["states"]["ask"]["transitions"]["silence_timeout"] = "ask"
    with pytest.raises(sim.ScriptValidationError, match="unbounded cycle.*ask"):
        sim.validate_script(simple)


def test_multi_state_cycle_and_persistent_retry_budget(simple):
    states = simple["states"]
    states["ask"] = prompt("repeat")
    states["repeat"] = prompt("ask", "yes")
    with pytest.raises(sim.ScriptValidationError, match="unbounded cycle"):
        sim.validate_script(simple)
    states["ask"]["max_retries"] = 1
    call = sim.simulate_call(simple, "normal_accept")
    assert call["outcome"] == "rejected"
    assert call["turn_count"] == 4
    assert call["retry_count"] == 2
    assert call["transcript"][-1]["exhausted"] == ["ask"]


def test_bounded_state_does_not_hide_an_uncapped_subcycle(simple):
    states = simple["states"]
    states["ask"] = prompt("b", max_retries=2)
    states["b"] = prompt("c", "yes")
    states["c"] = prompt("b", "ask")
    with pytest.raises(sim.ScriptValidationError, match="unbounded cycle"):
        sim.validate_script(simple)


def test_fallback_loop_after_both_caps_are_spent(simple):
    states = simple["states"]
    states["ask"] = prompt("yes", "b", max_retries=0)
    states["b"] = prompt("no", "ask", max_retries=1)
    with pytest.raises(sim.ScriptValidationError, match="unbounded cycle"):
        sim.validate_script(simple)


def test_zero_cap_and_multiple_exhausted_states(simple):
    states = simple["states"]
    states["ask"] = prompt("b", "b", max_retries=0)
    states["b"] = prompt("ask", "no", max_retries=0)
    states["b"]["transitions"]["callback_scheduled"] = "yes"
    call = sim.simulate_call(simple, "normal_accept")
    assert call["turn_count"] == 2
    assert call["retry_count"] == 0
    assert call["transcript"][-1]["exhausted"] == ["ask", "b"]
    assert call["terminal_state"] == "no"


def test_deep_acyclic_script_uses_no_recursive_walk(simple):
    states = simple["states"]
    for index in range(1200):
        states[str(index)] = prompt(str(index + 1) if index < 1199 else "ask")
    simple["start"] = "0"
    result = sim.simulate_call(simple, "normal_accept")
    assert result["turn_count"] == 1201
    assert result["outcome"] == "converted"


@pytest.mark.parametrize(("scenario", "outcome", "turns", "retries", "second"), [
    ("normal_accept", "converted", 1, 0, None),
    ("polite_reject", "rejected", 1, 0, None),
    ("hard_reject", "rejected", 1, 0, None),
    ("barge_in_interrupt", "converted", 2, 0, "clarify"),
    ("silence_timeout", "timeout", 3, 2, "offer"),
    ("human_transfer_request", "escalated_human", 1, 0, None),
    ("voicemail_detected", "voicemail", 1, 0, None),
    ("background_noise_reprompt", "converted", 2, 1, "offer"),
    ("objection_price", "rejected", 2, 0, "price"),
    ("objection_timing", "rejected", 2, 0, "timing"),
    ("callback_scheduled", "converted", 1, 0, None),
    ("carrier_drop", "dropped", 1, 0, None),
])
def test_booking_branches(pair, scenario, outcome, turns, retries, second):
    call = sim.simulate_call(pair[0], scenario, seed=42)
    assert call["outcome"] == outcome
    assert call["turn_count"] == turns
    assert call["retry_count"] == retries
    entries = call["transcript"]
    times = [entry["at_ms"] for entry in entries]
    assert times[0] == 0
    assert all(a < b for a, b in zip(times, times[1:]))
    replies = [entry for entry in entries if "event" in entry]
    assert len(replies) == turns
    assert replies[0]["event"] == scenario
    assert replies[-1]["next_state"] == call["terminal_state"]
    assert all(entry["text"] for entry in entries)
    assert sum(entry.get("retry", False) for entry in entries) == retries
    if second:
        assert entries[2]["state"] == second
    if scenario == "barge_in_interrupt":
        assert entries[0]["interrupted"]
        latency = call["interrupt_recovery_ms"]
        assert 512 <= latency <= 768
        assert entries[2]["at_ms"] - entries[1]["at_ms"] == latency
    else:
        assert call["interrupt_recovery_ms"] is None
    if scenario == "silence_timeout":
        assert all(reply["event"] == scenario for reply in replies)
        assert replies[-1]["exhausted"] == ["offer"]
        assert times[1] >= 5000
    if scenario in {"voicemail_detected", "carrier_drop"}:
        assert entries[0]["interrupted"]
        assert entries[-1]["role"] == "system"
    if scenario == "callback_scheduled":
        assert call["terminal_state"] == "callback"


def test_objection_responses_and_sample_isolation(pair):
    a, b = pair
    assert sim.simulate_call(b, "objection_price", seed=2)["outcome"] == "converted"
    result = sim.simulate_call(b, "objection_timing", seed=42)
    assert result["terminal_state"] == "callback"
    assert result["transcript"][3]["event"] == "callback_scheduled"
    a["states"]["price"]["responses"] = {"normal_accept": 1}
    assert sim.simulate_call(a, "objection_price")["outcome"] == "converted"
    assert sim.simulate_call(sim.sample_script(), "objection_price")["outcome"] == "rejected"


def test_script_controls_outcomes_and_subsequent_events(simple):
    ask = simple["states"]["ask"]
    ask["transitions"]["normal_accept"] = "no"
    ask["transitions"]["silence_timeout"] = "ask"
    ask["fallback"] = "yes"
    ask["max_retries"] = 4
    ask["responses"] = {"human_transfer_request": 1}
    assert sim.simulate_call(simple, "normal_accept")["outcome"] == "rejected"
    result = sim.simulate_call(simple, "silence_timeout")
    assert result["turn_count"] == 2
    assert result["transcript"][-1]["event"] == "human_transfer_request"
    assert result["outcome"] == "converted"


def test_multiple_interrupts_and_unrecovered_interrupts(simple):
    ask = simple["states"]["ask"]
    ask["transitions"]["barge_in_interrupt"] = "ask"
    ask["responses"] = {"barge_in_interrupt": 1}
    ask["max_retries"] = 2
    batch = sim.simulate_calls(simple, 3, scenario_weights={"barge_in_interrupt": 1})
    delays = []
    for call in batch["calls"]:
        replies = call["transcript"][1::2]
        assert "interrupt_recovery_ms" not in replies[-1]
        measured = [entry["interrupt_recovery_ms"] for entry in replies[:-1]]
        assert call["interrupt_recovery_ms"] == mean(measured)
        delays.extend(measured)
    assert batch["summary"]["recovered_interrupts"] == 6
    assert batch["summary"]["avg_interrupt_recovery_ms"] == mean(delays)


def test_seed_reproducibility_replay_and_no_global_random_changes(pair):
    before = random.getstate()
    batch = sim.simulate_calls(pair[0], 100, seed=123)
    assert batch == sim.simulate_calls(pair[0], 100, seed=123)
    other = sim.simulate_calls(pair[0], 100, seed=124)
    assert [c["scenario"] for c in batch["calls"]] != [c["scenario"] for c in other["calls"]]
    assert random.getstate() == before
    for call in batch["calls"]:
        assert call == sim.simulate_call(pair[0], call["scenario"], call["seed"])
    assert sim.run_ab_test(*pair, calls=251, seed=3) == sim.run_ab_test(*pair, calls=251, seed=3)


def test_response_probabilities_drive_follow_up_and_allow_roundoff(pair):
    script = pair[0]
    price = script["states"]["price"]
    del price["responses"]
    price["response_probabilities"] = {"normal_accept": 0.0, "polite_reject": 1.0}
    assert sim.simulate_call(script, "objection_price")["outcome"] == "rejected"
    price["response_probabilities"] = {"normal_accept": 1 - 1e-14, "polite_reject": 0}
    assert sim.simulate_call(script, "objection_price")["outcome"] == "converted"


@pytest.mark.parametrize("mode", ["transcripts", "ab"])
def test_stress_determinism_and_wall_time(pair, mode):
    """Time only the public API. Compare every record or the entire A/B report."""
    def run():
        start = perf_counter()
        if mode == "transcripts":
            result = sim.simulate_calls(pair[0], calls=5000, seed=42)
        else:
            result = sim.run_ab_test(*pair, calls=5000, seed=42)
        elapsed = perf_counter() - start
        assert elapsed < 2.0, f"{mode} took {elapsed:.3f}s for 5,000 calls"
        return result

    first = run()
    assert first == run()
    if mode == "transcripts":
        records = first["calls"]
        assert len(records) == first["summary"]["calls"] == 5000
        assert all(c["transcript"] and c["turn_count"] > 0 for c in records)
        assert {c["scenario"] for c in records} == set(sim.SCENARIOS)
        assert {c["outcome"] for c in records} == set(sim.OUTCOMES)
        assert Counter(c["outcome"] for c in records) == first["summary"]["outcome_counts"]
    else:
        assert first["a"]["scenario_counts"] == first["b"]["scenario_counts"]
        for arm in (first["a"], first["b"]):
            assert arm["calls"] == sum(arm["outcome_counts"].values()) == 2500


@pytest.mark.parametrize(("successes", "total", "low", "high"), [
    (0, 1, 0.0, 0.7934506856227626),
    (1, 1, 0.2065493143772374, 1.0),
    (1, 2, 0.0945312057342307, 0.9054687942657693),
    (0, 10, 0.0, 0.2775327998628892),
    (10, 10, 0.7224672001371107, 1.0),
    (50, 100, 0.4038315303659957, 0.5961684696340044),
    (20, 50, 0.2760838973025654, 0.5381856225241063),
])
def test_wilson_95_reference_intervals(successes, total, low, high):
    assert sim.wilson_ci(successes, total) == pytest.approx((low, high), abs=1e-12)


def test_wilson_boundaries_and_complement_symmetry():
    for total in (1, 2, 3, 10, 100, 5000):
        assert sim.wilson_ci(0, total)[0] == 0.0
        assert sim.wilson_ci(total, total)[1] == 1.0
        for successes in (0, 1, total // 2, total - 1, total):
            low, high = sim.wilson_ci(successes, total)
            assert 0 <= low <= successes / total <= high <= 1
            assert sim.wilson_ci(total - successes, total) == pytest.approx(
                (1 - high, 1 - low), abs=1e-12
            )


def test_two_sided_pooled_z_reference_and_direction():
    result = sim.two_proportion_z_test(30, 100, 50, 100)
    assert result["z"] == pytest.approx(2.886751345948129)
    assert result["p_value"] == pytest.approx(0.003892417122778627, abs=1e-12)
    assert result["significant"] is True
    reverse = sim.two_proportion_z_test(50, 100, 30, 100)
    assert reverse["z"] == -result["z"]
    assert reverse["p_value"] == result["p_value"]
    # Unequal sizes, pooled rate 60/150 = 0.4.
    assert sim.two_proportion_z_test(10, 50, 50, 100)["z"] == pytest.approx(
        0.3 / math.sqrt(0.24 * 0.03)
    )


@pytest.mark.parametrize(("a", "n_a", "b", "n_b", "adequate"), [
    (0, 1, 0, 1, False),
    (1, 1, 1, 1, False),
    (0, 10, 0, 30, False),
    (10, 10, 30, 30, False),
    (1, 3, 2, 6, False),
    (5, 10, 5, 10, True),
    (20, 100, 40, 200, True),
])
def test_no_rate_difference_including_zero_variance(a, n_a, b, n_b, adequate):
    test = sim.two_proportion_z_test(a, n_a, b, n_b)
    assert test["z"] == 0
    assert test["p_value"] == 1
    assert test["significant"] is False
    assert test["normal_approximation_ok"] is adequate


@pytest.mark.parametrize(("n", "p_value"), [
    (1, 0.15729920705028513),
    (2, 0.04550026389635842),
    (100, 2.088487583762545e-45),
])
def test_opposite_conversion_extremes(n, p_value):
    # Pooling zero and full conversion gives p = 1/2 and |z| = sqrt(2n).
    for a, b, direction in [(0, n, 1), (n, 0, -1)]:
        result = sim.two_proportion_z_test(a, n, b, n)
        assert result["z"] == pytest.approx(direction * math.sqrt(2 * n))
        assert result["p_value"] == pytest.approx(p_value, rel=1e-12, abs=0)
        assert result["normal_approximation_ok"] is (n >= 10)
        assert result["significant"] is (p_value < 0.05)


def test_small_sample_report_avoids_unreliable_significance_claim(simple, pair):
    simple["states"]["ask"]["transitions"]["normal_accept"] = "no"
    simple["states"]["ask"]["fallback"] = "yes"
    report = sim.run_ab_test(simple, pair[1], calls=4, scenario_weights={"normal_accept": 1})
    assert report["z_test"]["p_value"] < 0.05
    markdown = sim.render_markdown(report)
    assert "below five" in markdown
    assert "The difference is" not in markdown


def test_expected_count_cutoff_is_inclusive_on_both_tails():
    for successes in (5, 45):
        assert sim.two_proportion_z_test(successes, 50, successes, 50)["normal_approximation_ok"]
    for successes in (4, 46):
        assert not sim.two_proportion_z_test(successes, 50, successes, 50)["normal_approximation_ok"]


@pytest.mark.parametrize(("successes", "total"), [(0, 0), (2, 1), (-1, 10), (True, 3), (1, 3.0)])
def test_invalid_binomial_counts(successes, total):
    with pytest.raises(ValueError):
        sim.wilson_ci(successes, total)
    with pytest.raises(ValueError):
        sim.two_proportion_z_test(1, 10, successes, total)


def test_sample_size_reference_symmetry_and_power():
    assert sim.recommended_sample_size(0.10, 0.12) == 3841
    assert sim.recommended_sample_size(0.12, 0.10) == 3841
    assert sim.recommended_sample_size(0.20, 0.30) == 294
    assert sim.recommended_sample_size(0.20, 0.30, power=0.9) > 294
    assert sim.recommended_sample_size(0.20, 0.30, alpha=0.01) > 294


@pytest.mark.parametrize(("first", "second", "kwargs"), [
    (0.3, 0.3, {}),
    (-0.1, 0.3, {}),
    (0.3, 1.01, {}),
    (math.nan, 0.3, {}),
    (0.2, 0.3, {"alpha": 0}),
    (0.2, 0.3, {"power": 1}),
])
def test_invalid_planning_inputs(first, second, kwargs):
    with pytest.raises(ValueError):
        sim.recommended_sample_size(first, second, **kwargs)


def test_stratified_weights_ties_and_conditional_means(pair):
    weights = {"hard_reject": 0.1, "normal_accept": 0.1, "polite_reject": 0.1}
    batch = sim.simulate_calls(pair[0], 8, scenario_weights=weights)
    assert Counter(call["scenario"] for call in batch["calls"]) == {
        "normal_accept": 3, "polite_reject": 3, "hard_reject": 2
    }
    assert batch["summary"]["avg_interrupt_recovery_ms"] is None
    assert batch["summary"]["rejection_rate"] == 5 / 8
    assert batch["summary"]["conversion_rate"] == 3 / 8
    reverse = dict(reversed(list(weights.items())))
    assert batch == sim.simulate_calls(pair[0], 8, scenario_weights=reverse)


def test_summary_recomputed_from_individual_records(pair):
    batch = sim.simulate_calls(pair[1], 200)
    summary, calls = batch["summary"], batch["calls"]
    assert len(calls) == summary["calls"] == 200
    outcomes = Counter(c["outcome"] for c in calls)
    assert outcomes == summary["outcome_counts"]
    assert summary["avg_turn_count"] == mean(c["turn_count"] for c in calls)
    delays = [c["interrupt_recovery_ms"] for c in calls if c["interrupt_recovery_ms"] is not None]
    assert len(delays) == summary["recovered_interrupts"] == 14
    assert summary["avg_interrupt_recovery_ms"] == mean(delays)
    for field, outcome in (("conversion", "converted"), ("rejection", "rejected"),
                           ("voicemail", "voicemail"), ("escalation", "escalated_human")):
        assert summary[field + "_rate"] == outcomes[outcome] / 200


def test_sample_ab_comparison_and_arm_replay(pair):
    report = sim.run_ab_test(*pair, calls=10000, seed=42)
    a, b = report["a"], report["b"]
    assert a["calls"] == b["calls"] == 5000
    assert a["seed"] != b["seed"]
    assert a["scenario_counts"] == b["scenario_counts"] == {
        scenario: weight * 50 for scenario, weight in sim.DEFAULT_WEIGHTS.items()
    }
    for arm in (a, b):
        assert arm["escalation_rate"] == 0.05
        assert arm["voicemail_rate"] == 0.08
        assert sum(arm["outcome_counts"].values()) == 5000
        assert arm["conversion_ci_95"] == list(sim.wilson_ci(arm["outcome_counts"]["converted"], 5000))
    assert 0.04 < report["conversion_difference"] < 0.08
    assert report["conversion_difference"] == b["conversion_rate"] - a["conversion_rate"]
    assert b["rejection_rate"] < a["rejection_rate"]
    assert b["avg_interrupt_recovery_ms"] < a["avg_interrupt_recovery_ms"]
    assert report["z_test"]["significant"] is True
    assert report["sample_size"]["per_arm"] == 1377
    assert report["sample_size"]["total"] == 2754
    assert sim.simulate_calls(pair[0], 5000, a["seed"])["summary"] == a


def test_odd_total_and_same_conversion_under_forced_scenario(pair):
    report = sim.run_ab_test(*pair, calls=17, scenario_weights={"normal_accept": 1})
    assert report["a"]["calls"] == 9
    assert report["b"]["calls"] == 8
    assert report["conversion_difference"] == 0
    assert report["z_test"]["p_value"] == 1
    markdown = sim.render_markdown(report)
    assert "n/a" in markdown and "below five" in markdown


@pytest.mark.parametrize("invalid", [
    {}, {"unknown": 1}, {"normal_accept": 0}, {"normal_accept": -1},
    {"normal_accept": True}, {"normal_accept": math.nan}, {"normal_accept": math.inf},
])
def test_invalid_scenario_weights(pair, invalid):
    with pytest.raises(ValueError, match="scenario_weights"):
        sim.run_ab_test(*pair, scenario_weights=invalid)
    with pytest.raises(ValueError, match="scenario_weights"):
        sim.simulate_calls(pair[0], scenario_weights=invalid)


def test_invalid_scenario_seed_and_batch_sizes(pair):
    with pytest.raises(ValueError, match="scenario"):
        sim.simulate_call(pair[0], "fax")
    with pytest.raises(ValueError, match="seed"):
        sim.simulate_calls(pair[0], seed=None)
    with pytest.raises(ValueError, match="calls"):
        sim.simulate_calls(pair[0], 0)
    with pytest.raises(ValueError, match="calls"):
        sim.run_ab_test(*pair, calls=1)


def cli(*args, status=0):
    result = subprocess.run(
        [sys.executable, "-B", str(Path(sim.__file__).resolve()), *map(str, args)],
        capture_output=True, text=True, encoding="utf-8", timeout=15, check=False,
    )
    assert result.returncode == status, (result.stdout[:500], result.stderr)
    assert "Traceback" not in result.stderr
    if status == 0:
        assert result.stderr == ""
    return result


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_cli_builtin_demo_and_text_output():
    assert "Valid script booking_v1" in cli("validate-script").stdout
    assert "Conversion" in cli("simulate", "--calls", 20).stdout
    demo = cli("ab-test", "--calls", 1000, "--seed", 42).stdout
    for term in ("booking_v1", "booking_v2", "Wilson 95% CI", "p =", "calls per arm"):
        assert term in demo


def test_cli_file_validation_success_and_failure(tmp_path, simple):
    path = write_json(tmp_path / "input script.json", simple)
    valid = cli("validate-script", "--script", path, "--json")
    assert json.loads(valid.stdout) == {"valid": True, "name": "short", "states": 3}
    del simple["states"]["ask"]["fallback"]
    write_json(path, simple)
    invalid = cli("validate-script", "--script", path, "--json", status=2)
    payload = json.loads(invalid.stdout)
    assert payload["valid"] is False
    assert "fallback" in payload["errors"][0]
    assert invalid.stderr == ""


@pytest.mark.parametrize(("case", "message"), [
    ("empty", "states must be a nonempty object"),
    ("loop", "unbounded cycle: ask -> ask"),
    ("unreachable", "unreachable state: orphan"),
    ("under", "ask.response_probabilities: probabilities must sum to 1"),
    ("over", "ask.response_probabilities: probabilities must sum to 1"),
    ("zero_weights", "finite positive sum"),
    ("overflow_weights", "finite positive sum"),
])
def test_cli_validate_script_edge_cases(tmp_path, simple, case, message):
    states = simple["states"]
    if case == "empty":
        states.clear()
    elif case == "loop":
        states["ask"]["transitions"]["silence_timeout"] = "ask"
    elif case == "unreachable":
        states["orphan"] = {"outcome": "timeout"}
    elif case in ("under", "over"):
        states["ask"]["response_probabilities"] = {
            "normal_accept": 0.6, "polite_reject": 0.3 if case == "under" else 0.5,
        }
    else:
        weight = 0 if case == "zero_weights" else 1e308
        states["ask"]["responses"] = {"normal_accept": weight, "polite_reject": weight}
    path = write_json(tmp_path / "invalid.json", simple)
    result = cli("validate-script", "--script", path, "--json", status=2)
    diagnostic = json.loads(result.stdout)
    assert diagnostic["valid"] is False
    assert any(message in error for error in diagnostic["errors"])
    assert result.stderr == ""


def test_cli_validate_accepts_probabilities_and_relative_weights(tmp_path, pair):
    script = pair[0]
    price = script["states"]["price"]
    del price["responses"]
    price["response_probabilities"] = {"normal_accept": 0.2, "polite_reject": 0.8}
    script["states"]["timing"]["responses"] = {"normal_accept": 0.3, "polite_reject": 0.4}
    path = write_json(tmp_path / "valid.json", script)
    assert json.loads(cli("validate-script", "--script", path, "--json").stdout)["valid"]


@pytest.mark.parametrize(("contents", "message"), [
    ("{", "line 1"),
    ('{"states":{"a":1,"a":2}}', "duplicate JSON key"),
])
def test_cli_bad_json_is_structured(tmp_path, contents, message):
    path = tmp_path / "broken.json"
    path.write_text(contents, encoding="utf-8")
    result = cli("validate-script", "--script", path, "--json", status=2)
    assert message in json.loads(result.stdout)["errors"][0]


def test_cli_simulation_and_weights_file(tmp_path, simple):
    simple["states"]["ask"]["prompt"] = "¿Le interesa una visita?"
    script_path = write_json(tmp_path / "script.json", simple)
    weights = {"normal_accept": 3, "hard_reject": 2}
    weights_path = write_json(tmp_path / "weights.json", weights)
    result = cli("simulate", "--script", script_path, "--calls", 500, "--seed", 42,
                 "--weights", weights_path, "--json")
    batch = json.loads(result.stdout)
    assert batch == sim.simulate_calls(simple, 500, 42, weights)
    assert batch["summary"]["outcome_counts"]["converted"] == 300


@pytest.mark.parametrize("fmt", ["json", "markdown"])
def test_cli_ab_files_and_stdout(tmp_path, pair, fmt):
    a_path = write_json(tmp_path / "a.json", pair[0])
    b_path = write_json(tmp_path / "b.json", pair[1])
    output = tmp_path / "report"
    args = ("ab-test", "--script-a", a_path, "--script-b", b_path,
            "--calls", 1000, "--seed", 42, "--format", fmt,
            "--baseline-rate", 0.20, "--target-rate", 0.30)
    completed = cli(*args, "--out", output)
    assert completed.stdout == ""
    text = output.read_text(encoding="utf-8")
    assert text == cli(*args).stdout
    expected = sim.run_ab_test(*pair, calls=1000, seed=42, baseline_rate=0.2, target_rate=0.3)
    if fmt == "json":
        assert json.loads(text) == expected
    else:
        assert text.strip() == sim.render_markdown(expected)
        assert "294 calls per arm" in text
        assert "B minus A" in text


def test_cli_invalid_input_and_output_paths(tmp_path):
    missing = tmp_path / "missing"
    assert "error:" in cli("simulate", "--script", missing, status=2).stderr
    assert "calls" in cli("ab-test", "--calls", 1, status=2).stderr
    assert "error:" in cli("ab-test", "--out", missing / "report", status=2).stderr
    bad_weights = write_json(tmp_path / "weights.json", None)
    assert "weights" in cli("simulate", "--weights", bad_weights, status=2).stderr


def test_cli_invalid_script_does_not_overwrite_output(tmp_path, simple):
    simple["states"]["ask"]["transitions"]["normal_accept"] = "missing"
    bad_script = write_json(tmp_path / "bad.json", simple)
    report = tmp_path / "report.md"
    report.write_text("keep this", encoding="utf-8")
    invalid = cli("ab-test", "--script-b", bad_script, "--out", report, status=2)
    assert "unknown target" in invalid.stderr
    assert report.read_text(encoding="utf-8") == "keep this"
