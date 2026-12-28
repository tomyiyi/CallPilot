# Batch outbound call scheduler

`batch_scheduler.py` runs on Python 3.10+ with the standard library and SQLite.
Each campaign has an independent queue, retry policy, start rate and pause flag.
The CLI requires an explicit simulator or a Python dialer. The simulator makes no
network calls and records real outcomes in the selected database, so use a test
campaign for simulations.

## Try it offline

Run these commands from the directory containing the module. The first command
creates the SQLite database and imports two distinct contacts.

```sh
python3 batch_scheduler.py --db demo.sqlite import demo - --rate 4 <<'CSV'
phone,variables,group
(202) 555-0100,"{""priority"":2}",A
+1 202 555 0100,{},duplicate
+1 202 555 0101,{},B
CSV
python3 batch_scheduler.py --db demo.sqlite run demo --simulate COMPLETED --limit 1
python3 batch_scheduler.py --db demo.sqlite status demo
python3 batch_scheduler.py --db demo.sqlite pause demo
python3 batch_scheduler.py --db demo.sqlite resume demo
python3 batch_scheduler.py --db demo.sqlite run demo --simulate VOICEMAIL
python3 batch_scheduler.py --db demo.sqlite cancel demo
python3 batch_scheduler.py --db demo.sqlite report demo --format markdown
python3 batch_scheduler.py --db demo.sqlite events demo --after 0
```

The final report should show two attempts, one `COMPLETED` and one `VOICEMAIL`.
Use `--help` after a command for its options. All times in the database and
event stream are Unix seconds. Delays and leases are in seconds.

`cancel NAME` permanently cancels every contact with queued or in-flight work.
Its JSON response includes `cancelled_count`, `progress_pct` and terminal state
counts. A call already handed to the dialer cannot be recalled.

## Import rules

- `import NAME PATH` accepts UTF-8 CSV with an optional BOM. Use `-` for stdin.
  Supply a `phone` column and optionally a `variables` column containing a JSON
  object. Empty variables become `{}`. Other columns add string values to the
  object. A key appearing in both places makes that row invalid.
- Numbers starting with `+` or `00` are international. Spaces, dots, hyphens and
  parentheses around digits are accepted. The default country code is `1` for
  ten-digit numbers or eleven digits starting with `1`. For another country,
  set e.g. `--country-code 44` and supply national numbers without a trunk prefix.
  Use `--country-code +` (Python `country_code=None`) to require international input.
- Stored numbers use `+` and 8–15 ASCII digits, first digit nonzero. Prefix `1`
  requires 11 digits including the country code. These structural checks cannot
  establish assignment or reachability. Extensions are rejected.
- The first valid row per normalized number wins within a campaign. Reimport
  with the same settings to append new numbers while preserving existing
  payloads, attempts and outcomes. A cancelled campaign is closed to imports.
- The import result includes `inserted`, `duplicates`, `invalid` and a list of
  errors with line numbers. Invalid rows are skipped. A bad header or CSV syntax
  error rolls back the whole import. Blank lines are ignored.

## Dialer contract

Pass a callable taking one `Call` and returning an outcome string or `State`.
The callable may be async. This example exercises a retry without calling anyone.

```python
import io
import sys
from batch_scheduler import BatchScheduler, Call, RetryPolicy, State

def dial(call: Call) -> State:
    return State.BUSY if call.attempt == 1 else State.COMPLETED

with BatchScheduler(":memory:", events=sys.stdout) as runner:
    runner.import_csv("trial", io.StringIO("phone\n2025550100\n"),
                      policy=RetryPolicy(busy_delay=0.25), rate=4)
    summary = runner.run("trial", dial)
    assert summary["attempts"] == 2
```

For a persistent run, pass a database path. Inside an event loop use
`await runner.run_async("trial", dial)`. Both entry points accept sync and
async callbacks. Synchronous callbacks run inline, so use an async adapter for
blocking I/O in an event loop. For the CLI use `run NAME --dialer my_module:dial`
with a trusted, importable Python module.

### Pre-dial safety guard

Pass `guard=` (also accepted as `pre_dial_guard=`) to `BatchScheduler`, `run` or `run_async`. The callback receives
the same `Call` object as the dialer and may be synchronous or async. It can
return a `GuardDecision`, a string action, a two-item `(action, reason)` tuple,
or a mapping with `action`, `reason` and optional `defer_until` fields. Actions
are `allow`, `defer` and `skip`.

```python
from batch_scheduler import GuardDecision

def callpilot_guard(call):
    if is_quiet_hours():
        return GuardDecision.defer("quiet hours", until=next_call_window())
    if daily_quota_reached(call.campaign):
        return "skip", "daily quota reached"
    if cooldown_active(call.phone):
        return {"action": "defer", "reason": "per-number cooldown",
                "defer_until": cooldown_ends(call.phone)}
    return GuardDecision.allow("CallPilot safety checks passed")

with BatchScheduler("demo.sqlite", guard=callpilot_guard) as runner:
    runner.run("trial", dial)
```

`allow` proceeds to the dialer. `defer` returns the contact to the queue with
the supplied absolute Unix deadline. If the deadline is omitted or already in
the past, the scheduler uses its poll interval. A guard defer does not consume
an attempt. `skip` records a `CANCELLED` contact with zero provider attempts
and emits a `guard_skipped` event containing the reason. Guard defer and skip
decisions release the reserved rate slot because no dial started. A guard exception or
invalid return value fails closed as a skip with an exception class in the
reason. The guard is an injected callback, so this module does not import
CallPilot or `safety_guard`.

The callback receives `phone`, `variables`, `campaign`, `contact_id`, one-based
`attempt`, `leave_message`, `dispatch_id` and `idempotency_key`. Pass the
idempotency key to the provider. If the provider detects voicemail, the dialer
should leave a message only when requested and return `VOICEMAIL` either way.
The scheduler has no telephony or message delivery backend.

## Scheduling and recovery

`PENDING` contacts are ordered by due time and then insertion ID. The runner
commits `DIALING` before calling the provider, releases the SQLite transaction
during the call, then commits the outcome and retry deadline together.
The latest outcome remains visible while waiting to retry.

| Dialer outcome | Default action | Import options |
| --- | --- | --- |
| `COMPLETED` | Stop | — |
| `BUSY` | Retry after 30 seconds | `--busy-delay` |
| `NO_ANSWER` | Retry after `min(3600, 60 * 2**(attempt - 1))` | `--no-answer-delay`, `--max-delay` |
| `VOICEMAIL` | Stop after the dialer handles voicemail | `--leave-message` |
| `FAILED` | Stop unless a fixed retry delay is configured | `--failed-delay` |

- `--max-attempts` defaults to 3, including the initial attempt. All outcomes
  share the attempt counter. Delays start when the callback finishes. An
  exception or invalid result becomes `FAILED` with the exception class logged.
- Each campaign allows one in-flight dispatch. `--rate` defaults to 1 start per
  second. The next start must satisfy both the retry deadline and the saved
  minimum spacing of `1 / rate`, even after a restart.
- Run again against the same database to continue from the checkpoint.
  `--limit N` bounds dispatches per invocation, including recovery replays.
  `--due-only` (Python `wait=False`) returns when a wait would be required.
  By default the runner waits and checks controls at least once a second
  during sleeps. Python callers can inject `clock`, `sleep` and `poll_interval`.
- A crash or task interruption can leave an unconfirmed `DIALING` attempt.
  After the lease expires, a runner replays that attempt with its original
  idempotency key and a new dispatch ID. Late results from an older dispatch
  are ignored. Set `--lease-seconds` (default 120) **longer than the provider
  timeout**, including overhead. Leases are fixed and can expire during a slow call.
- **Delivery is at least once.** A crash after the provider accepted a call
  can cause a repeated request. Provider-side deduplication is necessary to
  avoid duplicate calls. Keys identify logical attempts within a database.
  Namespace them if multiple databases share the same provider account.

Use a separate connection per thread or process. `pause NAME` stops further
dispatches and allows the current result to commit. `resume NAME` enables work
again. Start `run` again if the runner has exited. `cancel NAME` permanently marks
unfinished contacts `CANCELLED` and preserves terminal outcomes. Cancellation
cannot recall a request already sent to a provider.

## Progress and reports

`run` writes one JSON object per committed event to stdout. Python callers can
pass an open text stream as `events=`. The database journal also records imports
and controls from other connections. Replay it with `events NAME --after SEQ`
or `runner.iter_events(name, after=seq)`. The cursor is exclusive. Persist the
last processed `seq` to catch up after a stream failure. Sequence numbers are
global, so gaps within a campaign are expected. Protect the database since it
contains numbers and variables. Progress events omit both.

Every live and replayed JSONL event includes `progress_pct` and
`estimated_remaining_seconds`. `progress_pct` is the percentage of contacts
with terminal work, including `CANCELLED` contacts. It is `100.0` for an empty
campaign. The estimate is a deterministic seconds estimate based on the next
eligible deadline, current rate and outstanding contacts. It is `0.0` when no
work remains and `null` while queued work is paused. These keys use snake case
to match Swift `Codable` properties such as `progress_pct`.

`status NAME` and `report NAME --format json` give the same snapshot. Campaign
status is `ACTIVE`, `PAUSED`, `CANCELLED` or `FINISHED`. The latter means no work
remains, including when the campaign has unsuccessful outcomes. `next_at` is
the next eligible start (or lease recovery time during a call), subject to pause.

`report NAME --format csv` and `--format markdown` show one row per current
contact state and a total. Attempts include prior retries, grouped by each
contact's current state. A replay does not increment attempts. Scheduled counts
include pending contacts and retries. A terminal contact has no remaining work.
At every snapshot, total contacts equal scheduled plus dialing plus terminal.

## Tests

With pytest installed, run the offline suite from this directory.

```sh
python3 -B -m pytest -q -p no:cacheprovider test_batch_scheduler.py
```
