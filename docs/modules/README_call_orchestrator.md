# CallPilot v3 call orchestrator

`call_orchestrator.py` connects the six sibling modules on one asyncio event loop per host. Use one `CallOrchestrator` per call. Python 3.10+ and the standard library are sufficient at runtime. The host owns Bluetooth signaling, dialing, provider transport, ASR capture and the SwiftUI keyboard shortcut.

## Try it offline

Run from the directory containing the Python modules.

```sh
python3 -B call_orchestrator.py preflight
python3 -B call_orchestrator.py preflight --rtt-ms 750
python3 -B call_orchestrator.py dry-run
python3 -B call_orchestrator.py replay --no-save - <<'JSONL'
{"id":"a","speaker":"caller","text":"你","sequence":1}
{"event":"Cmd+T"}
{"id":"a","speaker":"caller","text":"你好","sequence":2,"final":true}
{"event":"whisper","text":"Ask for the new time"}
{"event":"resume_ai"}
{"event":"hangup"}
{"event":"undo_hangup"}
{"id":"b","start_ms":900,"speaker":"assistant","text":"Appointment rescheduled to Friday at 10:00.","final":true}
{"event":"end"}
JSONL
```

| Command | Output and effects |
| --- | --- |
| `preflight` | One JSON verdict. No quota reservation, audio session or booking. |
| `dry-run` | A built-in conversation, silence alert, takeover, whisper and undo. Streams all seven event types without writing bookings. |
| `replay [FILE\|-]` | Reads a UTF-8 JSON object per line from a file or stdin. Streams JSONL and saves eligible appointments to `./bookings.json` by default. Choose `--bookings PATH` or `--no-save`. |

All three commands default to synthetic HFP probes, a provider health snapshot, an in-memory guard and a fixed clock at `2026-12-28T12:00:00Z`. They use the real sibling logic. Simulations send no audio and make no network requests. The CLI never dials a number.

Only `dry-run` shortens the audio watchdog to 50 ms and pauses for 100 ms to trigger an actual silence alert. Live calls and `replay` retain the 12-second default. A blocked preflight still ends the stream immediately.

Use `--now` with an ISO 8601 timestamp to anchor relative appointments and quiet hours. Set `--timezone UTC` (default) or `--timezone Asia/Shanghai`. Naive times use the selected zone. Use `--number`, `--primary`, `--language`, `--target-language` and `--rtt-ms` to vary a scenario. The default call language is English, with an 80 ms `gemini_live` primary and a healthy `qwen_omni` backup.

For a **live readiness check**, supply an E.164 destination and choose a guard database. This uses the current clock unless overridden, runs the local HFP quick probes and probes provider endpoints. SQLite can initialize its database and tables. `--guard-db` can also be used with simulated preflight.

```sh
python3 -B call_orchestrator.py preflight --live --number +12025550100 --guard-db safety_guard.sqlite3
```

Exit status 0 indicates an allowed verdict or successful session. Status 1 indicates a block or a session reporting closeout errors. Status 2 indicates a CLI or input error, with a JSON error on stderr. Keep stdout separate for the UI. Treat cue text, recaps, guard storage and booking files as private call data.

## Preflight and reservation

`await call.preflight()` returns an immutable `PreflightVerdict`. Previewing leaves quota and cooldown unchanged. `await call.start()` repeats the checks, prepares the arbiter, then calls the guard's atomic `record_call` before ringing. A competing reservation can still block the start. A blocked session emits one `preflight` event and closes without touching audio or running analysis.

| Verdict | Decision |
| --- | --- |
| `proceed` | Guard allowed, HFP passed and the requested provider was selected. |
| `warn_failover` | Allowed with an HFP warning, a provider change or both. Check `reasons` and `provider` to distinguish them. |
| `block` | Guard denial, failed HFP check, no healthy duplex route or an unavailable required dependency. A missing audio adapter blocks start. |

The guard checks quota, number cooldown, quiet hours and any supplied prompt. HFP runs with `quick=True`. The router applies its compatibility and health rules. RTT above 600 ms or loss of at least 5% degrades a provider. A broadcast-only route cannot satisfy a duplex call.

The verdict includes `allowed`, `primary`, `provider`, `fallbacks`, `reasons`, `safety_reason`, `hfp_status`, `hfp_issues` and `route_reason`. Later stages are skipped after a block. Use `verdict.to_dict()` for JSON serialization.

## Host integration

The example below runs with synthetic inputs. Replace `offline_call()` with `CallOrchestrator(number, audio=port, sco=sco, router=router, guard=guard)` to use host adapters. The hardware port must implement `audio_arbiter.AudioPort`. Pass a previously probed router to share circuit state across calls. Omitting it triggers live provider probing. A live orchestrator defaults to `safety_guard.sqlite3` and `bookings.json`. Set `bookings_path=None` to disable persistence. The offline helper disables persistence unless given a path.

```python
import asyncio
import sys
from call_orchestrator import offline_call

async def main():
    call = offline_call(rtt_ms=750)

    async def forward():
        async for line in call.events():
            sys.stdout.write(line)
            sys.stdout.flush()

    reader = asyncio.create_task(forward())
    try:
        async with call:
            if not call.verdict.allowed:
                return
            await call.feed_asr({"id": "s1", "text": "Hello", "final": True})
            call.takeover()
            call.whisper("Ask for the appointment time")
            call.resume_ai()
            note = await call.next_whisper()
            # The host can now pass note to the selected provider.
            call.request_hangup()
            call.undo_hangup()
    finally:
        await reader

asyncio.run(main())
```

- Bind Cmd+T to `call.takeover()` on the owning loop. It revokes the old AI input before opening the mic. Capture a new `call.arbiter.ai` after `resume_ai()`. Use `call.arbiter.mic` during takeover. Send immutable 16 kHz mono PCM16LE frames with the captured input's `send(frame)`.
- Pass incoming PCM to `call.arbiter.observe_caller(frame)`. The default 12-second watchdog watches caller and AI audio together while AI owns the route. It rearms after audible activity. ASR text alone does not measure acoustic activity.
- `whisper(text)` queues a private note. A provider worker can await `next_whisper()` until it returns `None` on release. Delivery pauses under human control. The replay consumer discards delivered notes. Their text never enters subtitles or analysis.
- `request_hangup()` mutes immediately. `undo_hangup()` restores the previous owner before the three-second deadline. Use `await call.wait_closed()` to let the deadline expire. A remote disconnect, `await call.end()` or context exit releases immediately. Multiple waiters share one recap.
- `feed_asr` takes a sibling `TranscriptChunk` or a mapping. Await it per update. Translation runs on a worker thread, leaving audio controls responsive. A stable ID lets the UI replace a partial with its final cue. The default translator uses the sibling's offline phrase rules. Supply a configured pipeline for broader coverage.

## Replay input

The CLI reads the command file before playback. Submit a bare ASR mapping or wrap it as `{"event":"asr","chunk":{...}}`. Supply `text`, a stable `id` or `segment_id`, and a boolean `final` or `is_final`. Without a final flag the update is partial. Other fields are `speaker` (default `caller`), `language`, `sequence`, `start_ms` and `end_ms`. Missing IDs default to speaker plus start time. Use distinct IDs when times are omitted. Times order the transcript and position cues. They do not introduce delays.

| Input `event` | Effect |
| --- | --- |
| `Cmd+T` or `takeover` | Switch to the human microphone. |
| `resume_ai` | Restore AI ownership and consume pending notes. |
| `whisper` | Queue a nonblank `text` value. |
| `hangup` / `undo_hangup` | Start or cancel the undo window. |
| `wait` | Wait for `seconds` of real time, ending early on release. Use 12.1 seconds to exercise the silence alert. |
| `end` | End immediately and ignore later commands. |

EOF ends an active call. If a hangup is pending, replay lets the timer expire. Invalid commands abort playback and suppress booking on context exit.

## SwiftUI JSONL stream

Drain `call.events()` with a single consumer. Every item is one LF-terminated JSON string. The per-call queue preserves order and does not drop events. Drain continuously for long calls. Decode each line by `event`. Every event contains `schema_version` (1), `call_id`, `seq` (starting at 1), `time` (monotonic seconds), `state` and `route`.

| Event | Additional fields |
| --- | --- |
| `preflight` | Verdict fields at the top level. This is always the first event. |
| `state` | `reason`, with `previous` and `dropped_frames` for transitions or `pending` for whisper notifications. |
| `subtitle_cue` | `cue` contains `cue_id`, `speaker`, `start_ms`, `end_ms`, `source_text`, `translated_text`, languages and `is_final`. The full pipeline also supplies readback and glossary metadata. |
| `silence_alert` | `channel`, `silent_seconds`, `caller_rms`, `ai_rms`. |
| `takeover` | `elapsed_ms`, `within_budget`, `dropped_frames`, `ai_muted`, `mic_open`. |
| `hangup_countdown` | `status`, `remaining_ms` and a monotonic `deadline` while pending. A zero value clears the countdown on undo or release. |
| `recap` | Terminal `recap` object, `booking_saved` boolean, nullable `booking_backup` filename and `errors` array. Wait for this after `RELEASED` to see persistence results. |

For Swift Foundation, decode each UTF-8 line as a separate object. Create a `JSONDecoder`, set `decoder.keyDecodingStrategy = .convertFromSnakeCase` and dispatch on the decoded `event` string. For example, `call_id` maps to `callId` and `caller_rms` maps to `callerRms`. Use `Double` for monotonic times, `Int` for `remainingMs` and optionals for unknown RMS values and cleared deadlines. The Swift test in `test_call_orchestrator.py` includes typed payloads for the complete demo and decodes its appointment timestamps using `.iso8601`.

## Closeout and recovery

Closeout waits for any accepted update still translating. It analyzes nonempty finalized source turns in time order. Stale updates, duplicate finals, translations and partial guesses cannot create a booking. The analyzer receives JSONL with the call ID, reference time and timezone. Human mic turns use the assistant role.

For a `confirmed` or `rescheduled` appointment with a resolved start, the writer appends the analyzer's six-field `booking_record` to a UTF-8 JSON array. The fields are `title`, `scheduled_at`, `reference_id`, `status_zh`, `notes` and `has_ics`. Each separate replay is a new call. Use `--no-save` when inspecting a recording again.

A same-directory temporary file is flushed and synced before `os.replace`. Cooperating POSIX writers lock the parent directory across the entire read, recovery, append and replace operation. Platforms without `fcntl` have in-process locking only.

On an eligible append, invalid UTF-8, malformed JSON, non-finite numbers or a value other than an array of objects trigger recovery. The writer saves the exact original bytes to a unique sibling file such as `bookings.json.corrupt-<random>.bak` and syncs it before replacing the damaged store. The new array starts with the current appointment. Earlier entries remain in the backup for manual recovery. Each successful recovery reports `booking_saved=true` and the backup filename in `booking_backup`. Ordinary appends report `booking_backup=null`.

If reading, staging, backing up or replacing fails, the original stays in place and the recap reports `booking_write_failed`. A completed backup can remain if replacement fails. Disabled saving and calls without a qualifying appointment leave the store untouched.

Missing siblings can be supplied through the constructor. A `guard` implements synchronous `check_call` and `record_call`. An `hfp_check` callable returns a report with `status` and `checks`. A `router` implements `select`. An `arbiter_factory` follows the `AudioArbiter` interface. Without these critical components a call blocks. Without `bilingual_subtitles`, a source-only cue reports `translation_available=false`. Without a working `analyzer`, closeout reports an unresolved outcome and skips persistence. Supply `pipeline` and `analyzer` to replace those adapters.

## Tests

The suite uses pytest without async plugins. Probes, audio and bookings stay isolated from the host's devices and data. With `swift` on PATH, the Foundation test feeds the CLI output directly into a Swift program using `JSONDecoder`. Only that check requires Swift. The cross-process writer test requires POSIX directory locking.

```sh
PYTHONPATH=/private/tmp/nlv/lib/python3.14/site-packages PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -B -m pytest -p no:cacheprovider -q test_call_orchestrator.py
```
