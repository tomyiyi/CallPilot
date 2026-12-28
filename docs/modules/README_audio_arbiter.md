# CallPilot Bluetooth HFP audio arbiter

`audio_arbiter.py` coordinates one call on one Python 3.10+ asyncio event loop.
It uses only the standard library. The host supplies an open audio adapter and,
optionally, a separate SCO handle. Bluetooth pairing, HFP signaling, codec
conversion, keyboard shortcuts and the AI provider belong to the host.

## Try it without hardware

Run this example from the directory containing `audio_arbiter.py`. The demo
records which route sent a frame and has no device-side audio buffer.

```python
import asyncio
import json
import struct

from audio_arbiter import AudioArbiter, CallPilotEventSink, Route


class DemoPort:
    def __init__(self):
        self.sent = asyncio.Queue()

    def set_route(self, route):
        self.route = route

    async def wait_writable(self):
        await asyncio.sleep(0.020)

    def write_pcm(self, frame):
        self.sent.put_nowait(self.route)

    async def aclose(self):
        self.route = Route.MUTED


async def main():
    port = DemoPort()
    sink = CallPilotEventSink()
    frame = struct.pack("<320h", *([1000, -1000] * 160))

    async def send_line(line):
        event = json.loads(line)
        print(event["event"], event["state"], event["route"])

    async with AudioArbiter(port, event_sink=sink, max_whispers=8) as call:
        forwarding = asyncio.create_task(sink.forward(send_line))
        call.ring()
        call.answer()
        tts = call.ai
        tts.send(frame)
        assert await port.sent.get() is Route.AI
        tts.send(frame)
        call.takeover()                  # Cmd+T
        assert not tts.send(frame)       # old TTS producer was revoked
        call.mic.send(frame)
        assert await port.sent.get() is Route.MIC
        call.queue_whisper("Ask for a time")
        sink.publish(call.snapshot())
        call.resume_ai()
        assert await call.next_whisper() == "Ask for a time"
        call.request_hangup()
        sink.publish(call.snapshot())
        assert call.undo_hangup()
        call.request_hangup()
        await call.commit_hangup()

    await forwarding


asyncio.run(main())
```

## Call lifecycle

Control methods run synchronously on the owning event loop. A command validates
its source state and completes its route change without yielding. Invalid
commands raise `InvalidTransition` before changing state. Each instance is single-use.

| Current state | Command or condition | Next state |
| --- | --- | --- |
| IDLE | `ring()` | RINGING |
| RINGING | `answer()` | AI_ACTIVE |
| AI_ACTIVE | `queue_whisper(text)` | WHISPER_INJECT |
| WHISPER_INJECT | `await next_whisper()` consumes the last command | AI_ACTIVE |
| AI_ACTIVE or WHISPER_INJECT | `takeover()` | HUMAN_TAKEOVER |
| HUMAN_TAKEOVER | `resume_ai()` | WHISPER_INJECT if text is pending, otherwise AI_ACTIVE |
| RINGING or any live state | `request_hangup()` | HANGUP_PENDING |
| HANGUP_PENDING | `undo_hangup()` before the deadline | Exact previous state |
| HANGUP_PENDING | Deadline or `await commit_hangup()` | RELEASED |
| Any state | Context exit, `await release()` or fatal audio error | RELEASED |

Whispers use a separate text FIFO. Queuing more text in WHISPER_INJECT or
HUMAN_TAKEOVER leaves routing unchanged. A consumer can wait in
`await call.next_whisper()` across takeovers and pending hangups. Delivery resumes
only with AI ownership. Release discards queued text and wakes readers with
`None`. The host forwards delivered text to the provider.

### Whisper backpressure

`max_whispers` defaults to 32. The original `whisper_capacity` keyword remains
available as an alias. Supply only one capacity. A full queue emits
`whisper_overflow` with `policy`, `action`, `pending` and `max_whispers`.

| `whisper_overflow` | Action | Effect |
| --- | --- | --- |
| `"reject"` (default) | `rejected` | Preserve the FIFO and raise `asyncio.QueueFull` to the sender. |
| `"drop_oldest"` | `dropped_oldest` | Evict the oldest command, append the new one and emit `whisper_queued`. |

`"drop-oldest"` also selects `"drop_oldest"`. Both policies preserve audio
ownership. Only accepted commands generate `whisper_queued`. Events exclude
the contents of accepted, rejected and evicted whispers.

## Audio adapter and takeover timing

Supply an object implementing `AudioPort`. Use immutable, nonempty mono
PCM16 little-endian frames at 16,000 Hz. A 20 ms frame has 320 samples and 640
bytes. Raw PCM carries no rate or channel metadata, so convert in the adapter.

* `set_route(Route.MUTED)` must synchronously gate TX and flush previously
  buffered output. `Route.AI` and `Route.MIC` select a single outbound source.
  Incoming caller audio remains independent. Pass it to `call.observe_caller(frame)`
  in any live state to get RMS.
* `await wait_writable()` handles pacing and backpressure. It must support
  cancellation and must never transmit. `write_pcm(frame)` commits one frame
  immediately. Keep the synchronous hooks nonblocking and avoid calling back
  into the arbiter from them.
* Capture `call.ai` or `call.mic` once per producer activation. Its `send(frame)`
  returns `True` on enqueue and `False` after revocation. Stop the corresponding
  producer when revoked. Reacquire an input for a **new** producer after resume
  or undo. The PCM FIFO holds `pcm_capacity=32` frames by default and raises
  `asyncio.QueueFull` on overflow.
* Both handles implement `async aclose()`. Closing the adapter must unblock
  any remaining readiness waits. Keep the event loop running through context exit.

Bind Cmd+T to `call.takeover`. From another thread, schedule the callback with
`loop.call_soon_threadsafe(call.takeover)`. The arbiter revokes the AI input,
clears queued frames, cancels the writer, mutes and flushes the adapter, then
opens the mic. A writer checks input identity after awaiting capacity and
immediately before committing PCM. Even a delayed cancellation cannot transmit
an old frame after AI resumes.

The **under 50 ms** budget covers the software switch from command entry to
mic activation. Event-loop scheduling delay, Bluetooth transport latency and
already transmitted audio fall outside that measurement. Verify the adapter
on the target device. Python and asyncio provide no hard real-time guarantee.

## Silence watchdog

The watchdog runs in AI_ACTIVE and WHISPER_INJECT. It measures caller frames
on receipt and AI frames on successful write. RMS uses raw signed sample units.
Only energy above `rms_threshold=200.0` resets a stream's silence clock.
Missing frames count as silence. Intentional muting or human takeover stops
the watchdog, and returning to AI starts fresh clocks.

With `silence_seconds=12.0` and `silence_mode="both"`, the watchdog emits one
`silence_alert` after both streams have been quiet for 12 seconds. Speech on
either side rearms it. Set `silence_mode="each"` for independent alerts and
rearming. The host chooses whether to prompt, stop provider work or hang up.

## SwiftUI event stream

Each `AudioArbiter` has a `call.event_sink`. To supply one explicitly, pass
`event_sink=CallPilotEventSink(max_events=256)`. Use one sink per call and one
consumer per sink. Run `sink.forward(send_line)` as a separate task. It awaits
your asynchronous transport callback for each complete line, including the
final `released` event. Await that task after context exit to finish delivery
and surface any transport error. The callback can write `line.encode("utf-8")`
to an asyncio stream writer and await `writer.drain()`. Each line already ends
in a single LF.

For direct queue consumption, read `await call.events.get()` and call
`call.events.task_done()` after processing. This uses the same queue as
`forward()`. If the consumer falls behind, publishing evicts the oldest queued
event and increments `call.dropped_events`. A slow transport never runs inside
takeover. Publishing after the final event returns `False`.

Each record includes `schema_version` 1, `event`, monotonic `time` in seconds,
`state` and `route`.
Transition records include `previous`, `reason` and `dropped_frames`. Takeover adds
`elapsed_ms`, `within_budget`, `ai_muted` and `mic_open`. Silence alerts include
`channel`, `silent_seconds`, `caller_rms` and `ai_rms` (null until observed).
The silence alert uses raw RMS for the current watchdog interval.

### Snapshot schema

`call.snapshot()` returns a single JSON line on the owning event loop. Reading
it leaves the queue and call state unchanged. Use
`call.event_sink.publish(call.snapshot())` to include a snapshot at the UI's
chosen refresh rate. The following example shows a pending hangup.

```json
{"schema_version":1,"event":"snapshot","time":728.5,"state":"HANGUP_PENDING","route":"MUTED","pending_whispers":2,"caller_rms_dbfs":-120.0,"ai_rms_dbfs":-6.020599913279624,"hangup_remaining_ms":1500}
```

- `pending_whispers` counts undelivered commands, including those held for
  AI resume or hangup undo.
- `caller_rms_dbfs` and `ai_rms_dbfs` are null until the first received caller
  frame or successfully committed AI frame. They retain the last levels across
  route changes. Mic output never updates AI levels. The conversion uses
  `20 × log10(RMS / 32768)` with a finite floor of −120 dBFS for silence.
- `hangup_remaining_ms` is null outside HANGUP_PENDING. During the window it
  is the remaining whole milliseconds rounded up, clamped at zero if the
  timer callback is still waiting to run.

In Swift, split the UTF-8 stream at LF, read the `event` discriminator and
decode snapshot records with `JSONDecoder.keyDecodingStrategy = .convertFromSnakeCase`.
The following model uses the corresponding property names.

```swift
struct AudioSnapshot: Decodable {
    let schemaVersion: Int
    let event, state, route: String
    let time: Double
    let pendingWhispers: Int
    let callerRmsDbfs, aiRmsDbfs: Double?
    let hangupRemainingMs: Int?
}
```

## Hangup and cleanup

`request_hangup()` mutes both sources and starts a monotonic `undo_seconds=3.0`
window. It retains whisper text and discards buffered PCM. Undo returns `True`
on success. A late undo before the timer callback runs commits and returns
`False`. Once RELEASED, undo raises `InvalidTransition`. Keep the context open
through the window. Exiting the context immediately initiates release.

RELEASED means that all inputs have been revoked. Use `await call.wait_released()`
to wait for cleanup without shortening the window. Concurrent release callers
share one cleanup task. It attempts audio and SCO close once each, joins writers
and emits `released`. Context exit waits for cleanup even on cancellation.
Playback or cleanup failures surface as `ReleaseError` with the underlying
exceptions in `.errors`. Synchronous route failures initiate cleanup and propagate
to the command caller.

## Tests

Only pytest is needed for tests. Each async test runs its own event loop.

```sh
python -m pip install pytest
python -m pytest -q test_audio_arbiter.py
```

Tests use simulated SCO/audio handles, actual asyncio timers, clock advancement
for longer deadlines, blocked writes, competing commands and PCM fixtures.
Integration cases cover snapshot encoding, whisper overflow, rapid route
switches under load and a stalled UI consumer.
