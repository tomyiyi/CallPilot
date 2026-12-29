# Call script A/B simulator

Model an outbound conversation as a finite state machine, replay a single caller, or compare two scripts on the same mix of initial scenarios. Python 3.10+ and the standard library are enough to run the simulator. It makes no calls, contacts no services and uses no audio. All utterances and timings are synthetic.

## Try the built-in booking experiment

Run these commands from the directory containing `call_script_ab_simulator.py`.

```sh
python3 call_script_ab_simulator.py validate-script --script booking_v1 --json
python3 call_script_ab_simulator.py simulate --script booking_v2 --calls 500 --seed 42
python3 call_script_ab_simulator.py ab-test --calls 1000 --seed 42
```

The last command compares `booking_v1` and `booking_v2` in Markdown. **The call count is the total budget.** With 1,000 calls, each arm gets 500. For odd totals, A gets the extra call.

In the seed-42 demo, A converted 229 of 500 calls (45.8%) and B converted 259 (51.8%). The estimated difference was +6.0 percentage points with a two-sided p-value of about 0.058. This misses the 5% significance threshold. The example illustrates a result under explicit assumptions about caller behavior. It provides no evidence of actual customer response.

Both examples count a booked visit or an agreed callback as a conversion. Change the callback terminal's `outcome` to match your business definition. The revised script assumes faster interruption handling, offers a free first visit, and offers a callback to busy callers. Its assumed acceptance probability on price objections is 65% versus 20% in A. Its callback probability on timing objections is 70% versus a 10% immediate booking probability in A. **Editing prompt text alone does not estimate persuasion.** Edit `responses` and transitions to express a different behavioral hypothesis.

## Use your own scripts

Export editable copies of the built-ins with the Python API. The example writes two files in the current directory.

```sh
python3 - <<'PY'
import json
from pathlib import Path
from call_script_ab_simulator import sample_script

for path, name in [("a.json", "booking_v1"), ("b.json", "booking_v2")]:
    Path(path).write_text(json.dumps(sample_script(name), indent=2), encoding="utf-8")
PY
```

```sh
python3 call_script_ab_simulator.py validate-script --script a.json --json
python3 call_script_ab_simulator.py simulate --script a.json --calls 500 --seed 42 --json > calls.json
python3 call_script_ab_simulator.py ab-test --script-a a.json --script-b b.json --calls 1000 --seed 42 --format json --out report.json
python3 call_script_ab_simulator.py ab-test --script-a a.json --script-b b.json --calls 1000 --seed 42 --format markdown --out report.md
```

- `validate-script` checks the schema and graph. With `--json` it returns `valid` and either the script name and state count or an `errors` list on stdout.
- `simulate` defaults to 500 calls and requires at least one. Text mode prints the summary. JSON includes `summary` and an array of `calls` with complete transcripts. This can be large.
- `ab-test` defaults to 1,000 calls and requires at least two. JSON contains `a` and `b` summaries, `conversion_difference`, `z_test` and `sample_size`. Markdown shows the comparison and the scenario allocations. Both formats omit individual transcripts. Omit `--out` for stdout. An output path must have an existing parent directory and the file will be replaced.
- Both batch commands default to seed 42 and accept `--weights path.json`. Use `--help` after a command to see its options. Successful commands exit 0. Invalid arguments, scripts or files exit 2 with a diagnostic on stderr, except for the structured script diagnostics from `validate-script --json`.

### Minimal script

Save this example as a UTF-8 JSON file. It offers one retry after silence or noise, then times out. Unmapped events also take the fallback. For a real design, map rejections, voicemail, transfers and disconnects to distinct terminals as in the built-ins.

```json
{
  "name": "short_offer",
  "start": "ask",
  "states": {
    "ask": {
      "prompt": "May I book your introductory visit?",
      "transitions": {
        "normal_accept": "booked",
        "polite_reject": "declined",
        "hard_reject": "declined",
        "silence_timeout": "ask",
        "background_noise_reprompt": "ask"
      },
      "max_retries": 1,
      "fallback": "no_answer"
    },
    "booked": {"outcome": "converted", "prompt": "Your visit is booked."},
    "declined": {"outcome": "rejected"},
    "no_answer": {"outcome": "timeout"}
  }
}
```

### Script rules

The root object requires a nonempty `name`, a `start` referring to a non-terminal state and a `states` object keyed by state name. State names are local to the script. Duplicate JSON keys, unknown fields, unknown events, dangling references and invalid field types fail validation.

| Field | Meaning |
| --- | --- |
| `prompt` | Required nonempty agent text for a live state. Optional closing line for a terminal. |
| `transitions` | Required nonempty mapping from event names to target states for a live state. |
| `fallback` | Required state to use on an unmapped event or when this state's retries are exhausted. |
| `max_retries` | Optional nonnegative integer counting allowed visits **after** the first. Zero permits one visit. |
| `responses` | Optional relative weights for follow-up events. For example, `{"normal_accept": 3, "polite_reject": 1}` gives a 75% acceptance probability. |
| `response_probabilities` | Optional probabilities for follow-up events. Each must be finite and in [0, 1]. Their sum must be 1 within an absolute tolerance of 1e-12. For example, `{"normal_accept": 0.75, "polite_reject": 0.25}`. |
| `recovery_ms` | Optional positive integer for nominal barge-in recovery on the interrupted state. Default 500 ms, with approximately ±20% random variation. |
| `outcome` | Marks a terminal. One of `converted`, `rejected`, `voicemail`, `escalated_human`, `dropped`, `timeout`. Only `prompt` may accompany it. |

Choose at most one of `responses` and `response_probabilities` per state. Use `response_probabilities` when an incomplete distribution should fail validation. For example, 0.3 and 0.4 sum to 0.7 and fail this check. Under `responses`, the same values describe a 3-to-4 ratio. A zero or nonfinite sum is invalid in either field.

Validation rejects empty scripts and checks structural reachability from `start` through transitions and fallback edges, including reachability of terminal states. A live state with no transitions is a dead end even if it has a fallback. Every reachable cycle must eventually force progress. To test this, the validator keeps only fallback edges for states with retry caps and all outgoing edges for uncapped states. A remaining cycle is rejected, including an uncapped self-loop or a loop between spent fallbacks.

The simulator tracks visits per state for the entire call. When an attempted entry exceeds its cap, it follows that state's fallback immediately without another prompt. A chain of spent states is recorded in `exhausted`. Returning to a previously prompted state counts as one retry even when another state intervened.

## Scenario mix and caller behavior

The initial event is fixed by the scenario. On later turns the current state's `responses` or `response_probabilities` determines the event. With neither field, a silent caller stays silent and other callers answer `normal_accept`. The script's transitions and fallbacks decide the outcome. The table shows the built-in behavior.

| Initial scenario | Default share | Booking behavior |
| --- | ---: | --- |
| `normal_accept` | 30% | Book the visit. |
| `polite_reject` | 17% | Acknowledge a polite refusal and end. |
| `hard_reject` | 6% | End immediately after a request to stop. |
| `barge_in_interrupt` | 7% | Interrupt the offer, recover and clarify. |
| `silence_timeout` | 6% | Wait five seconds after each prompt, retry twice and time out. |
| `human_transfer_request` | 5% | Escalate to a person. |
| `voicemail_detected` | 8% | End on detection of a recorded greeting. |
| `background_noise_reprompt` | 4% | Repeat the offer after a masked reply. |
| `objection_price` | 6% | Explain pricing and draw a new response. |
| `objection_timing` | 5% | Try to finish now or offer a later call. |
| `callback_scheduled` | 4% | Confirm a callback and record a conversion. |
| `carrier_drop` | 2% | End when the connection is lost. |

For a custom mix, save an object such as `{"objection_price": 2, "objection_timing": 1}` as `weights.json` and pass `--weights weights.json`. Unlisted initial events get zero weight. Weights must be finite, nonnegative and have a positive finite sum. They need not add to one.

Each arm gets whole calls by the largest-remainder method. The simulator rounds quotas down and distributes leftover calls by descending fractional remainder, breaking ties in table order. Small batches can omit low-weight scenarios. The schedule is shuffled and separate seeded random streams drive the two arms. Equal-sized arms get identical initial scenario counts. Follow-up responses and timings remain random.

## Replay a call in Python

```python
from call_script_ab_simulator import (
    load_script, run_ab_test, simulate_call, simulate_calls, validate_script,
)

a = load_script("booking_v1")
b = load_script("booking_v2")
validate_script(a)
call = simulate_call(a, "barge_in_interrupt", seed=42)
for line in call["transcript"]:
    print(line["at_ms"], line["role"], line["text"])

batch = simulate_calls(a, calls=20, seed=7)
record = batch["calls"][0]
assert record == simulate_call(a, record["scenario"], record["seed"])

report = run_ab_test(a, b, calls=1000, seed=42)
arm = report["a"]
assert simulate_calls(a, arm["calls"], arm["seed"])["summary"] == arm
```

`load_script` reads a built-in name or JSON path. `validate_script` returns the decoded script unchanged or raises `ScriptValidationError` with an `errors` list. Simulation functions return JSON-compatible dictionaries. Use the same script, initial scenario and call seed for replay. To recreate an entire arm, use its own seed, call count and original `scenario_weights`. For reproducibility across environments, preserve the interpreter version too.

A turn is one live prompt and one caller or system event. A terminal sign-off adds no turn. Timestamps in `transcript` are milliseconds from the start. An interrupted prompt retains its planned text with `interrupted` set to true. Event entries record `next_state`, whether an unmapped event used `fallback`, and any `exhausted` states. The call includes `turn_count`, `retry_count`, `terminal_state` and `outcome`.

Recovery is the simulated gap from a barge-in event to the next agent prompt, including a closing line if present. `interrupt_recovery_ms` averages measured gaps within a call. `avg_interrupt_recovery_ms` averages all measured gaps across a batch. A call with no recovery contributes no sample. A missing mean is JSON `null` or Markdown `n/a`.

## Interpreting the statistics

All outcome rates divide by all calls in the arm, including drops and timeouts. Rates and `conversion_difference` in JSON are fractions. The signed difference is B minus A. Markdown expresses it in percentage points.

- `wilson_ci(successes, total)` returns a two-sided 95% Wilson score interval for one conversion rate. It also works with zero conversions or all conversions.
- `two_proportion_z_test(successes_a, n_a, successes_b, n_b)` pools conversions under equal rates, divides B minus A by the pooled standard error and reports the two-sided normal tail probability. Equal rates, including two all-zero or two all-one samples, give z = 0 and p = 1. Both sample sizes must be positive.
- In JSON, `significant` records the raw threshold comparison p < 0.05. Check `normal_approximation_ok` before interpreting it. For example, 0/2 versus 2/2 gives an approximate p of 0.0455 with only one expected conversion in each arm. When any expected count is below five, Markdown displays a caution and omits the significance conclusion.
- `recommended_sample_size(baseline_rate, target_rate, alpha=0.05, power=0.8)` rounds up the normal-approximation requirement **per arm** for an equal split. It uses pooled variance under the null and separate variances under the alternative. Set the planning assumptions before running the experiment. CLI defaults `--baseline-rate 0.30 --target-rate 0.35` require about 1,377 calls per arm. They do not change simulated outcomes.
- These are aggregate independent-binomial calculations. Fixed scenario quotas and synthetic response probabilities can change sampling variance. The z-test and Wilson intervals are illustrative and do not adjust for strata. A large simulation can expose a small difference built into the model without demonstrating real-world lift.

## Sample benchmark

These are local wall-clock measurements on macOS arm64, using seed 42 and the default scenario mix. Each workload ran once to warm up, then seven more times. All seven outputs matched the warm-up result exactly. The slowest measured run took 78.7 ms, within the 2,000 ms limit. Hardware and system load affect timings.

| Python | Workload | Calls | Median | Maximum |
| --- | --- | ---: | ---: | ---: |
| 3.14.7 | `simulate_calls` with transcripts | 5,000 | 40.5 ms | 44.1 ms |
| 3.14.7 | `run_ab_test` | 2,500 per arm | 38.2 ms | 38.8 ms |
| 3.10.20 | `simulate_calls` with transcripts | 5,000 | 71.9 ms | 78.7 ms |
| 3.10.20 | `run_ab_test` | 2,500 per arm | 68.7 ms | 69.3 ms |

Timings include validation, simulation and result construction. Interpreter startup, preparing the scripts, checking equality, JSON or Markdown formatting and disk I/O are outside the timed region. Run the following from the module directory to reproduce the measurements.

```python
from statistics import median
from time import perf_counter
from platform import machine, python_version, system

from call_script_ab_simulator import run_ab_test, sample_script, simulate_calls

print(system(), machine(), python_version())
a, b = sample_script("booking_v1"), sample_script("booking_v2")
for run, scripts in [(simulate_calls, (a,)), (run_ab_test, (a, b))]:
    reference = run(*scripts, calls=5000, seed=42)
    times = []
    for _ in range(7):
        start = perf_counter()
        result = run(*scripts, calls=5000, seed=42)
        times.append((perf_counter() - start) * 1000)
        assert result == reference
        del result
    print(run.__name__, f"median {median(times):.1f} ms, max {max(times):.1f} ms")
    assert max(times) < 2000
```

## Tests

Only the test suite needs pytest. The stress tests run each workload twice, require each invocation to finish in under two seconds and check equality of complete transcripts or A/B reports. Run the following command from the project directory.

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /opt/homebrew/bin/python3 -B -m pytest -p no:cacheprovider -v test_call_script_ab_simulator.py
```
