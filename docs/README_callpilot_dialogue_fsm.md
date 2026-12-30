# CallPilot dialogue FSM

[`callpilot_dialogue_fsm.py`](../engine/callpilot_dialogue_fsm.py) runs one call per
`DialogueFSM` using the Python 3.10+ standard library. A live adapter supplies voice
activity, transcripts, extracted slots and playback events. It also owns playback
cancellation and booking persistence. The engine uses only event time and keeps its
history in memory.

## Replay a call

From the repository root, run this UTF-8 JSONL example. The caller interrupts the
greeting, requests a table, then confirms the proposed details.

```sh
python3 engine/callpilot_dialogue_fsm.py replay <<'JSONL'
{"type":"ring","timestamp_ms":0}
{"type":"answer","timestamp_ms":100}
{"type":"overlap","timestamp_ms":400,"duration_ms":180,"rms":0.2}
{"type":"transcript","timestamp_ms":900,"text":"我姓林，五月一日晚上七点，两位。"}
{"type":"silence","timestamp_ms":900}
{"type":"slots","timestamp_ms":1250,"values":{"caller_name":"林","date_str":"2030-05-01","time_slot":"19:00","party_size":2}}
{"type":"response","timestamp_ms":1400}
{"type":"playback_end","timestamp_ms":2500}
{"type":"speech","timestamp_ms":2700}
{"type":"transcript","timestamp_ms":3000,"text":"确认。"}
{"type":"silence","timestamp_ms":3000}
{"type":"confirm","timestamp_ms":3350}
{"type":"response","timestamp_ms":3600}
{"type":"wrapup","timestamp_ms":4200}
{"type":"hangup","timestamp_ms":4300}
JSONL
```

Expect one barge-in, two turns, first-response times of 500 and 600 ms, and
`completed: true`. Each command prints one JSON object.

```sh
python3 engine/callpilot_dialogue_fsm.py summary call.jsonl
python3 engine/callpilot_dialogue_fsm.py validate-schema task.json
python3 engine/callpilot_dialogue_fsm.py replay call.jsonl --schema task.json
python3 engine/callpilot_dialogue_fsm.py benchmark --calls 500 --seed 42
PYTHONPATH=engine pytest -q tests/test_callpilot_dialogue_fsm.py
```

`replay` and `summary` read one call from a file or stdin. Both accept `--schema`
and live threshold overrides via `--no-speech-ms`, `--max-turn-ms`, `--silence-ms`,
`--barge-in-ms` and `--barge-in-rms`.
`validate-schema` defaults to the built-in booking schema. Use `-` for stdin.
Exit codes are 0 for success (including partial calls), 1 for incomplete benchmark
calls and 2 for invalid input. Replay errors identify the source line.

## Event contract

Create `call = DialogueFSM(config=Config(), schema=None)` once per call. Feed events
in order with `call.process(event)`. Each object has a `type`, a nonnegative integer
`timestamp_ms` and only the payload fields below. Timestamps must be nondecreasing.
Ties preserve input order. Invalid events
raise `ValueError` without advancing the clock or mutating the call.

| Event | Effect |
| --- | --- |
| `ring`, `answer` | Advance `idle → ringing → greeting`. |
| `playback_end` | Finish `greeting` or `speaking` and enter `listening`. |
| `speech`, `silence` | Mark caller voice activity changes while listening. |
| `response` | Mark first agent audio for this turn, moving `thinking → speaking`. |
| `overlap` | Report caller audio during greeting or speaking with integer `duration_ms` and normalized `rms` in [0, 1]. |
| `transcript` | Record caller `text` while listening or thinking. Voice activity and slot extraction are separate inputs. |
| `slots`, `confirm`, `reject` | Stage a `values` object, commit a proposal or discard it while listening or thinking. |
| `hold`, `resume` | Suspend an active conversation, cancelling current turn timers. Resume in fresh `listening` with slots preserved. |
| `wrapup`, `hangup` | Begin closing an active or held call. Hangup ends any live call, including ringing. `ended` is terminal. |
| `tick` | Advance a live call during gaps in external input. |

`process` returns the ordered transitions caused by the event. Schedule a `tick` at
`call.next_deadline_ms` when set, rescheduling after each event. Deadlines run before
events at the same time and retain their exact timestamps even on a late tick.
Replay stops at the last input. The default `Config` applies these rules.

- `no_speech_ms=5000` moves silent listening to `wrapup`. Once speech starts,
  `max_turn_ms=30000` forces `thinking` even during continuous speech.
- `silence_ms=350` ends the turn in `thinking` after uninterrupted silence.
  Speech cancels the pause. Repeated silence leaves the original deadline intact.
  The maximum turn limit wins ties.
- Overlap timestamps mark packet ends. Only contiguous, non-overlapping packets
  during the current playback with RMS at least `barge_in_rms=0.05` count toward
  `barge_in_ms=160`. At the qualifying packet end, cancel playback on the
  `interrupted` transition. The next transition immediately grants `listening`
  with caller speech already active.

## Slot proposals

The default schema requires `caller_name`, `date_str`, `time_slot` and `party_size`
in that prompt order. `notes` is optional. This example defines a custom task.

```json
{"slots":{"city":{"type":"string","prompt":"哪个城市？","priority":1},
          "seats":{"type":"integer","min":1,"max":8},
          "section":{"type":"string","choices":["inside","outside"],"required":false}}}
```

Types are nonblank `string`, `integer` with optional inclusive bounds, calendar
`date` (`YYYY-MM-DD`) and 24-hour `time` (`HH:MM`). Any type can restrict `choices`.
Required slots default to priority 100. Lower numbers come first, then declaration
order. `SlotFiller.update(values)` validates the entire patch before staging it.
`confirm()` requires a pending proposal and all required values. `reject()` drops
all pending edits and restores the last confirmation. Inspect `call.slots` for
merged values, confirmed and pending maps, missing names and the next prompt.

## Telemetry

`replay(lines)` accepts JSONL lines or decoded objects and returns the call.
`summary()` includes the final slot snapshot, state, endpoint count, barge-ins
and nearest-rank p50/p95. Completion requires an ended call with a confirmed
proposal and no pending edits. `report()` adds transitions, turns, transcripts and
slot history. Treat both outputs as potentially sensitive caller data.

First-response latency runs from the last silence onset to first agent audio,
including debounce. A forced endpoint during speech uses the cutoff time.
Unanswered turns have `null` latency and are excluded from percentiles. Empty
samples give `null` percentiles. The benchmark reports simulated first-response
latency separately from measured processing time per call and calls per second.
