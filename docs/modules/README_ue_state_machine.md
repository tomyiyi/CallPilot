# Voice dialer UE state machine

`ue_state_machine.py` models the keyboard and accessibility behavior of a macOS voice dialer in Python 3.10+. It uses only the standard library. Each run starts at the health banner with a virtual clock at zero. The same inputs produce the same trace.

The model accepts health results and measured or synthetic delays from the caller. SwiftUI owns the health probes, actual calls, VoiceOver delivery, booking storage and calendar file creation. The simulator emits UI state, announcements and action requests. It never places calls or writes files.

## Run a parity check

```sh
python3 -B ue_state_machine.py audit-flows
python3 -B ue_state_machine.py simulate --flow failover --locale zh
python3 -B ue_state_machine.py shortcuts --state active_call --locale en
```

Each command prints one JSON object. Exit code **0** means success, **1** means a failed check and **2** means invalid arguments, unreadable input or a malformed script. The default locale is `en`. Use `--locale zh` for Simplified Chinese.

- `simulate [FILE|-]` reads a JSON array from a UTF-8 file or stdin by default. It also accepts `--flow primary`, `--flow failover` or `--flow recovery` in place of a file. Use it for complete journeys or partial UI snapshots.
- `shortcuts [--state STATE]` lists the key, resolved action and localized VoiceOver label for each state and focus. For example, Return in the modal resolves to the focused option.
- `audit-flows [FILE|-]` runs all three built-in journeys by default. Supply a JSON object mapping names to script arrays to check your own suite. Each journey must reach recap and end on recap or a fresh preflight screen.

## Replay a keyboard journey

```sh
python3 -B ue_state_machine.py simulate - <<'JSON'
[
  {"key":"Return", "healthy":true},
  {"key":"Return", "contact":"Sample", "after_ms":800},
  {"key":"Return", "slots":{"time":"10:00","party":"2"}, "after_ms":1400},
  {"key":"Cmd+Return", "latency_ms":601, "expect":{"state":"failover_modal"}},
  {"key":"Cmd+.", "expect":{"error":"modal_trap","focus":"use_backup"}},
  {"key":"Return", "expect":{"provider":"backup"}},
  {"key":"Cmd+K", "expect":{"focus":"whisper"}},
  {"key":"Return", "text":"Confirm the time", "expect":{"effect":"send_whisper"}},
  {"key":"Cmd+T", "badge_ms":32, "expect":{"badge":"human"}},
  {"key":"Cmd+.", "expect":{"undo_remaining_ms":3000}},
  {"key":"Cmd+Z", "after_ms":2999, "expect":{"badge":"human"}},
  {"key":"Cmd+."},
  {"action":"advance", "ms":3000, "expect":{"state":"recap"}},
  {"action":"save", "expect":{"effect":"save_to_bookings"}},
  {"action":"export", "expect":{"effect":"export_ics","saved":true}}
]
JSON
```

A step supplies exactly one of `key` or `action`. Both paths enforce the same state and focus guards. Use the input fields in the table below with either path. A script can include `expect` with a subset of the resulting JSON fields. Comparisons are exact and type-sensitive. An unexpected rejection fails the run. To test a rejection, expect `"accepted":false` or the specific `error`. Timing violations always fail the run.

## Keyboard and direct actions

| State | Keys and actions | Behavior |
| --- | --- | --- |
| `preflight` | Return → `health` | Supply boolean `healthy`. Failure keeps the banner blocked with a retry announcement. Success focuses contact selection. |
| `quick_contact` | Return → `contact` | Commit a nonblank `contact` string. |
| `slot_fill` | Return → `fill` | Supply `slots` as a nonempty object with nonblank string keys and values. Whitespace is trimmed. |
| `ready` | Cmd+Return → `dial` | Supply `latency_ms`. The primary route connects at or below 600 ms. A higher reading opens the modal. |
| `failover_modal` | Tab / Shift+Tab, Return, Escape | Cycle through `use_backup`, `use_primary`, `cancel`. Return selects the focused option. Escape cancels and restores dial focus with the draft intact. |
| `active_call` | Cmd+K → `whisper`, Cmd+T → `takeover`, Cmd+. → `hangup` | In whisper focus, Return sends nonblank `text` via `send_whisper`. Escape uses `blur`. Either returns focus to the call. |
| `human_takeover` | Cmd+R → `resume_ai`, Cmd+. → `hangup` | The badge reads `human`. Pressing Cmd+T again leaves control with the human. |
| `hangup_pending` | Cmd+Z or Return → `undo` | The badge reads `muted`. Undo restores mode, focus and provider. Expiration opens the recap automatically. |
| `recap` | Cmd+S → `save`, Cmd+E → `export`, Cmd+N → `new_call` | Tab and Shift+Tab move between the three controls. Return activates the focused one. New call clears the draft and restarts preflight. |

Escape runs `reset` in contact, slot and ready screens. Tab wraps in both directions in the modal and recap. The corresponding direct actions are `next` and `previous`. While the modal is open, background controls cannot be invoked by keyboard or direct action.

The router accepts case-insensitive named keys, `Command` / `Cmd`, `Enter` / `Return`, `Esc` / `Escape` and compact Mac glyphs such as `⌘T` and `⇧Tab`. Modifiers must precede exactly one key. Duplicate, missing and extra modifiers never trigger a different shortcut. Stable rejection codes are `modifier_conflict`, `invalid_shortcut`, `unavailable`, `modal_trap` and `invalid_input`. Match these codes across locales and compare the localized strings separately.

## Timing and verification

All durations are nonnegative integer milliseconds. `after_ms` advances the clock **before** dispatch. Use `{"action":"advance","ms":3000}` to advance time alone. The dial and takeover events also consume their own reported durations. Avoid counting the same delay twice. Inputs with the same timestamp run in script order. Each key uses the modifiers on that event and the focus left by the preceding event.

| Measurement | Contract |
| --- | --- |
| Contact and slots | Under 3,000 ms from a successful health check through accepted slot submission. Preflight retries are excluded. |
| Failover | `latency_ms > 600` requires an explicit route decision. Exactly 600 ms connects directly. |
| Takeover badge | Under 50 ms from Cmd+T to the human badge. `badge_ms` defaults to zero for an instantaneous model transition. Supply measured SwiftUI latency to check a real render. |
| Undo toast | At 2,999 ms undo still works. At 3,000 ms expiry runs before input. Longer waits record expiry at its exact deadline, then the remaining idle time. |

`simulate` returns `ok`, `errors`, `locale`, `final`, `history`, `measurements` and `graph`. Each history row contains the resulting view, prior state, resolved action, acceptance, error, announcement and optional effect. The `voiceover` field labels the focused control. The `announcement` field is the live message, empty during idle time. A zero-based `step` groups timer and action events from one input. Expectations apply to the last event of that step. A measurement's `index` points into the full history.

The verifier checks trace continuity, monotonic time, legal actions, focus, data changes, rejection immutability, undo restoration and exact timeout delivery. The graph audit explores keyboard and timer transitions with representative inputs on both sides of each routing branch. It tracks focus, provider, health, undo target and recap flags, ignoring absolute time and the specific text entered. It checks every reachable view for paths to recap and restart, including cycles with no exit. Inspect `dead_ends`, `unreachable` and `unreachable_controls` for failures.

## Swift Foundation integration

Use the typed `Codable` models in `_SWIFT_CONTRACT` in `test_ue_state_machine.py` as a reference. Choose `Simulation`, `Shortcuts` or `Audit` by command for exit codes 0 and 1. Decode `InputError` for exit code 2.

```swift
let decoder = JSONDecoder()
decoder.keyDecodingStrategy = .convertFromSnakeCase
let report = try decoder.decode(Simulation.self, from: stdoutData)
```

Use property names such as `nowMs`, `undoDeadlineMs` and `fromState`. The key `voiceover` stays lowercase. History events flatten screen and action fields into the same object. Provider, badge, undo times, error and effect can be null. Preserve array order when multiple events share a timestamp. Compare state identifiers and error codes across languages. Read VoiceOver labels and announcements as UTF-8 strings.

Times use signed `Int64` milliseconds. A script that would put the clock or an undo deadline above `Int64.max` returns an input error. This also covers overflow from adding individually valid durations.

## Python integration

```python
from ue_state_machine import UEStateMachine, verify_history

machine = UEStateMachine("zh")
event = machine.dispatch(key="Return", healthy=True)
assert event.public()["focus"] == "contact"
assert event.announcement() == "检查通过，选择联系人"
assert verify_history(machine.history)["ok"]
```

At recap, `machine.view.recap` returns a fresh dictionary containing the contact, slots and provider. Bind the two buttons to `machine.dispatch("save")` and `machine.dispatch("export")`. Handle `event.effect` once per request. The first activation emits `save_to_bookings` or `export_ics` and marks its flag. Repeated activations emit no duplicate effect. The flags describe simulated actions and carry no acknowledgment from a storage service.

The in-memory views retain the draft. Public traces omit contact and slot contents and never include whisper text. Use synthetic inputs and non-sensitive flow names when sharing traces.

## Tests

With pytest available in the test environment, run only the module's suite without generating local bytecode or pytest caches.

```sh
python3 -B -m pytest -p no:cacheprovider -q test_ue_state_machine.py
```

The Foundation tests run when `swift` is on PATH. They send the CLI output through Swift's `JSONDecoder` and `JSONEncoder`, compare the decoded values and check English and Chinese announcements. The compiler uses a temporary module cache. Run with `-k foundation` to isolate these tests. Without Swift, pytest skips the three Foundation cases.
