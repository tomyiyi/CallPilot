# Voice turn and barge-in engine

`voice_turn_bargein_engine.py` models one outbound call as a stream of typed frames.
It detects caller speech, waits through hesitations, and cancels queued agent audio
when the caller interrupts. The runtime uses only the Python 3.10+ standard library.
The tests require pytest.

## Try an interruption

Run the following from the directory containing the module. Omit `--json` for a
readable event timeline.

```sh
python3 -B voice_turn_bargein_engine.py simulate-bargein --scenario bargein --sample-rate 8000 --seed 42 --json
python3 -B voice_turn_bargein_engine.py simulate-bargein --scenario hesitation --sample-rate 16000
python3 -B voice_turn_bargein_engine.py benchmark-turn --runs 200 --seed 42 --json
python3 -B voice_turn_bargein_engine.py analyze-vad --energy-db -35 --min-speech-ms 120 --json
```

The `bargein` scenario starts with 16 queued 100 ms chunks. The caller begins at
200 ms. At 360 ms the caller has spoken for 160 ms, three chunks have finished,
and part of the fourth has played. The engine cancels `greeting` and flushes 13
chunks, including the unplayed remainder of the fourth. The caller stops at
560 ms and the turn ends at 800 ms.

| `--scenario` | What to look for with the default 20 ms packets |
| --- | --- |
| `normal` | “好的。” leads to one endpoint after 240 ms of silence. |
| `hesitation` | “嗯...” buys 800 ms. Speech resumes after 400 ms and only the completed utterance ends the turn. |
| `bargein` | The interruption cancels `greeting`, empties the queue and gives the caller the turn. |
| `noisy_click` | A 5 ms click leaves the greeting playing. The state returns to `listening` when playback finishes. |

`simulate-bargein` defaults to `bargein`, 16000 Hz and seed 42. Both 8000 and
16000 Hz are supported. In JSON, missing trigger times, IDs and latencies are
`null`. A call without an interruption reports zero flushed frames.

## Stream a call

Create a fresh engine per call. Pass each frame to `process(frame)` to receive a
list of events, or use `stream(iterable)` to consume events lazily.

```python
from voice_turn_bargein_engine import (
    AcousticVAD, InterruptionFrame, SmartTurnDetector, TurnStateFrame,
    VoiceTurnBargeInEngine, scenario_frames,
)

engine = VoiceTurnBargeInEngine(
    vad=AcousticVAD(energy_db=-35, min_speech_ms=120, min_silence_ms=100),
    detector=SmartTurnDetector(short_wait_ms=240, hesitation_wait_ms=800, max_pause_ms=1400),
    barge_in_min_speech_ms=160,
)
for event in engine.stream(scenario_frames("bargein", sample_rate=8000)):
    if isinstance(event, InterruptionFrame):
        print("Cancel", event.cancelled_tts_id, "at", event.trigger_ms, "ms")
    elif isinstance(event, TurnStateFrame):
        print(event.timestamp_ms, event.state)

assert engine.barge_in_latencies_ms == [160]
assert engine.end_of_turn_latencies_ms == [240]
assert engine.queued_frames == 0
```

### Frame contract

| Direction | Frame | Meaning |
| --- | --- | --- |
| In | `AudioFrame(pcm, sample_rate, timestamp_ms)` | Mono little-endian signed PCM16 bytes or a sequence of signed int16 samples. The timestamp marks the first sample. |
| In | `TranscriptFrame(text, is_final, confidence)` | The latest speech recognition hypothesis for this turn. Each update replaces the prior text. Confidence ranges from 0 to 1. |
| In | `TTSAudioChunkFrame(tts_id, seq, duration_ms)` | One outbound chunk in playback order. Use one active ID, increasing nonnegative sequence numbers and positive integer durations. |
| Out | `VADFrame` | One decision per packet, with `speech_prob`, `is_speech`, RMS dBFS, ZCR, the floor and threshold used, and consecutive speech and silence durations. |
| Out | `TurnStateFrame` | A state and timestamp. A `pause_wait` event also gives the total target silence in `wait_ms`. A revised target can emit another `pause_wait`. |
| Out | `InterruptionFrame` | The trigger time, flushed frame count, cancelled TTS ID and observed barge-in latency. |

The media clock starts at zero. Supply chronological, non-overlapping packets,
typically 10–30 ms. Audio decisions use packet end times. Send actual silent
packets during pauses. Empty bytes and empty sample sequences raise `ValueError`
before RMS calculation. A packet containing even one zero sample is valid.
All-zero PCM gives −120 dBFS, zero ZCR and a speech score of zero.
A timestamp gap advances playout and resets continuous VAD
evidence, so missing samples cannot satisfy a speech or silence timer. Transcripts
and new TTS chunks take effect at the current clock time. No wall clock or sleeps
are involved.

The normal path is `listening → user_speaking → pause_wait → end_of_turn`.
Resumed speech returns the engine to `user_speaking`. A new TTS stream enters
`agent_speaking`. Natural queue exhaustion emits `listening`. On interruption the
engine clears its queue, records the cancelled ID and latency, then emits
`InterruptionFrame`, `interrupted` and `user_speaking` in that order.

The queue models playout from chunk durations. For a live integration, handle
`InterruptionFrame` by cancelling the matching producer and clearing any separate
transport buffer. The engine ignores late chunks for cancelled IDs for the life
of the call. Use a fresh ID for the next response. Audio already played cannot
be recalled.

Each new response starts its own overlap timer, even if the caller keeps
speaking. The rapid interruption test queues three distinct responses back to
back while the caller speaks continuously. At both sample rates, cancellations
occur at 160, 320 and 480 ms. The queue empties each time and late chunks from
all earlier responses are ignored.

## Detection and timing

### Layer 1 — acoustic evidence

The VAD computes RMS relative to 32768, with a digital silence floor of −120 dBFS.
Zero-crossing rate (ZCR) counts sign changes divided by the number of adjacent
sample pairs, counting a crossing through zeros once. The default gate requires
`0 < zcr <= 0.32` and energy at least `max(energy_db, noise_floor_dbfs + 8)`.
Non-voiced packets update the floor with a 500 ms exponential moving average.
`speech_prob` is a heuristic score. A score of 0.5 meets the instantaneous gate.

The stable `is_speech` flag switches on after 120 ms of continuous evidence and
stays on through silence shorter than 100 ms. Barge-in uses the consecutive voiced
duration overlapping current playout. This excludes hangover, time before the
agent began speaking, and any earlier burst separated by silence. The default
160 ms threshold is independent of the regular VAD onset threshold.

### Layer 2 — endpoint timing

| Evidence in the most recent hypothesis | Default total silence |
| --- | --- |
| Trailing filler such as “嗯...”, “那个”, “等一下”, “um” or “hold on”, ellipsis, comma or conjunction | `hesitation_wait_ms` = 800 ms |
| Terminal punctuation, an intent such as “好的”, “不用了”, “转人工”, “再见”, “OK”, “no thanks” or “goodbye”, or another confident final hypothesis | `short_wait_ms` = 240 ms |
| Missing or blank text, confidence below 0.5, or an inconclusive interim hypothesis | `max_pause_ms` = 1400 ms |

The last cue controls the wait in mixed Chinese-English speech. “好的but” and
“不用了，um” keep the 800 ms wait even on final transcripts. “嗯... OK” and
“please转人工” select 240 ms even on interim transcripts. English matching
ignores case and recognizes the boundary between Chinese and English without a
space. A word like “album” does not count as a trailing “um”.

The silence budget starts with the first silent packet and includes the VAD
release time. The engine must reach `pause_wait` before ending a turn. An updated
transcript can extend the budget or close a pause immediately if enough silence
has already elapsed. Configure positive integer waits in ascending order.

## Interpreting the diagnostics

Running `benchmark-turn --runs 200 --seed 42 --json` on Python 3.14.7 yielded
200 interruptions and 200 endpoints. The benchmark randomly selects 8 or 16 kHz
and 10, 15, 20, 25 or 30 ms packets for each trial. The table shows nearest-rank
percentiles of the measured media times.

| Metric | Measured from | p50 | p95 |
| --- | --- | ---: | ---: |
| `barge_in_latency_ms` | Start of continuous speech overlapping playback | 165 ms | 180 ms |
| `end_of_turn_latency_ms` | Start of the final silence | 240 ms | 250 ms |

### Barge-in latency by packet length

A separate run of `scenario_frames("bargein", sample_rate=rate, frame_ms=packet_ms, seed=seed)`
used seeds 42 through 241 for each combination. All 1,200 trials interrupted
playback and emptied the queue. Each cell below reports **p50 / p95** over 200 trials.

| Packet length | Samples at 8 kHz / 16 kHz | 8 kHz latency | 16 kHz latency |
| ---: | ---: | ---: | ---: |
| 10 ms | 80 / 160 | 160 / 160 ms | 160 / 160 ms |
| 20 ms | 160 / 320 | 160 / 160 ms | 160 / 160 ms |
| 30 ms | 240 / 480 | 180 / 180 ms | 180 / 180 ms |

The scenario aligns speech onset with a packet boundary. With 30 ms packets,
the fifth packet ends after 150 ms of speech and the sixth after 180 ms.
The sixth packet is the first to meet the 160 ms threshold at either rate.

These figures exclude network, device, speech recognition and TTS service
latency. `analyze-vad` runs noise, a click, silence, a 500 ms tone and trailing
silence through the configured VAD. It reports per-segment energy, ZCR, floor,
detected speech counts and the onset delay. A missed tone produces a `null` delay.

For custom probes, `synthetic_pcm(kind, duration_ms, sample_rate=16000, seed=42)`
yields audio packets for `silence`, `speech`, `noise` and `noisy_click`. Set
`timestamp_ms` to join consecutive segments. The speech fixture is a sine wave.
Real calls need validation on representative audio, including echo and background
talkers. The engine expects a caller channel and externally supplied transcripts.
It performs no echo cancellation, transcription or audio synthesis service calls.

## Test

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /opt/homebrew/bin/python3 -B -m pytest -p no:cacheprovider -v test_voice_turn_bargein_engine.py
```

On other systems, replace the interpreter path with a Python 3.10+ interpreter
that has pytest installed.
