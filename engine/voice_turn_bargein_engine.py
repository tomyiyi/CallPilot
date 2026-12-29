"""Deterministic, single-call voice activity, endpoint and TTS interruption pipeline."""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import struct
from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from typing import Literal, cast

SAMPLE_RATES = (8000, 16000)
SCENARIOS = ("normal", "hesitation", "bargein", "noisy_click")
TurnState = Literal[
    "listening",
    "user_speaking",
    "pause_wait",
    "end_of_turn",
    "agent_speaking",
    "interrupted",
]


def _positive_ms(value: int, name: str) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def _check_rate(sample_rate: int) -> None:
    if type(sample_rate) is not int or sample_rate not in SAMPLE_RATES:
        raise ValueError("sample_rate must be 8000 or 16000")


@dataclass(frozen=True, slots=True)
class AudioFrame:
    """Mono signed PCM16, little-endian. timestamp_ms denotes the first sample."""

    pcm: bytes | Sequence[int]
    sample_rate: int
    timestamp_ms: float

    def __post_init__(self) -> None:
        _check_rate(self.sample_rate)
        if not math.isfinite(self.timestamp_ms) or self.timestamp_ms < 0:
            raise ValueError("timestamp_ms must be finite and nonnegative")
        if not isinstance(self.pcm, bytes):
            try:
                pcm = struct.pack(f"<{len(self.pcm)}h", *self.pcm)
            except (TypeError, struct.error) as exc:
                raise ValueError("expected a sequence of int16 samples") from exc
            object.__setattr__(self, "pcm", pcm)
        if not self.pcm or len(self.pcm) % 2:
            raise ValueError("expected nonempty PCM16 data with an even byte count")

    @property
    def samples(self) -> tuple[int, ...]:
        # __post_init__ snapshots every input sequence as little-endian bytes.
        return struct.unpack(f"<{len(self.pcm) // 2}h", cast(bytes, self.pcm))

    @property
    def duration_ms(self) -> float:
        return len(self.pcm) * 500 / self.sample_rate

    @property
    def end_ms(self) -> float:
        return self.timestamp_ms + self.duration_ms


@dataclass(frozen=True, slots=True)
class VADFrame:
    speech_prob: float
    is_speech: bool
    timestamp_ms: float
    energy_dbfs: float
    zcr: float
    noise_floor_dbfs: float
    threshold_dbfs: float
    speech_ms: float
    silence_ms: float


@dataclass(frozen=True, slots=True)
class TranscriptFrame:
    text: str
    is_final: bool
    confidence: float

    def __post_init__(self) -> None:
        if not 0 <= self.confidence <= 1:
            raise ValueError("confidence must be in [0, 1]")


@dataclass(frozen=True, slots=True)
class TurnStateFrame:
    state: TurnState
    timestamp_ms: float
    wait_ms: int | None = None


@dataclass(frozen=True, slots=True)
class InterruptionFrame:
    trigger_ms: float
    flushed_frames: int
    cancelled_tts_id: str
    barge_in_latency_ms: float


@dataclass(frozen=True, slots=True)
class TTSAudioChunkFrame:
    tts_id: str
    seq: int
    duration_ms: int

    def __post_init__(self) -> None:
        if not self.tts_id.strip():
            raise ValueError("tts_id cannot be empty")
        if type(self.seq) is not int or self.seq < 0:
            raise ValueError("seq must be a nonnegative integer")
        _positive_ms(self.duration_ms, "duration_ms")


InputFrame = AudioFrame | TranscriptFrame | TTSAudioChunkFrame
OutputFrame = VADFrame | TurnStateFrame | InterruptionFrame


def _features(samples: tuple[int, ...]) -> tuple[float, float]:
    squares = crossings = previous = 0
    for sample in samples:
        squares += sample * sample
        # Count a transition through a run of exact zeros just once.
        if sample:
            crossings += previous * sample < 0
            previous = sample
    rms = math.sqrt(squares / len(samples)) / 32768
    return 20 * math.log10(max(rms, 1e-6)), crossings / max(len(samples) - 1, 1)


class AcousticVAD:
    """Track consecutive evidence separately from the debounced speech decision."""

    def __init__(
        self,
        *,
        energy_db: float = -35,
        min_speech_ms: int = 120,
        min_silence_ms: int = 100,
    ) -> None:
        if not -120 <= energy_db <= 0:
            raise ValueError("energy_db must be in [-120, 0]")
        _positive_ms(min_speech_ms, "min_speech_ms")
        _positive_ms(min_silence_ms, "min_silence_ms")
        self.energy_db = energy_db
        self.min_speech_ms = min_speech_ms
        self.min_silence_ms = min_silence_ms
        self.noise_floor_dbfs = min(-60.0, energy_db - 8)
        self._end_ms: float | None = None
        self._speech_ms = self._silence_ms = 0.0
        self._speaking = False

    def process(self, frame: AudioFrame) -> VADFrame:
        if self._end_ms is not None:
            if frame.timestamp_ms < self._end_ms:
                raise ValueError("audio frames must be chronological and non-overlapping")
            if frame.timestamp_ms > self._end_ms:
                # Missing audio cannot establish continuous speech or silence.
                self._speech_ms = self._silence_ms = 0.0
                self._speaking = False
        self._end_ms = frame.end_ms
        energy, zcr = _features(frame.samples)
        floor = self.noise_floor_dbfs
        threshold = max(self.energy_db, floor + 8)
        # Reject DC and broadband noise. The score is an uncalibrated energy ramp.
        plausible = 0 < zcr <= 0.32
        prob = min(1.0, max(0.0, 0.5 + (energy - threshold) / 24)) if plausible else 0.0
        if prob >= 0.5:
            self._speech_ms += frame.duration_ms
            self._silence_ms = 0.0
            if self._speech_ms >= self.min_speech_ms:
                self._speaking = True
        else:
            self._speech_ms = 0.0
            self._silence_ms += frame.duration_ms
            if self._silence_ms >= self.min_silence_ms:
                self._speaking = False
            # A time-based moving average behaves consistently across packet sizes.
            alpha = 1 - math.exp(-frame.duration_ms / 500)
            self.noise_floor_dbfs += alpha * (max(-96.0, energy) - floor)
        return VADFrame(
            prob,
            self._speaking,
            frame.end_ms,
            energy,
            zcr,
            floor,
            threshold,
            self._speech_ms,
            self._silence_ms,
        )


class SmartTurnDetector:
    """Choose a silence budget from the latest interim or final ASR hypothesis."""

    # ASCII word boundaries allow an English cue right after Chinese text
    # ("好的but") while preventing suffix matches inside words ("album").
    _hesitation = re.compile(
        r"(?:嗯|呃|那个|等一下|但是|不过|可是|然后|因为|所以|而且|并且|还有|或者|以及|如果|和|但|或"
        r"|\b(?:and|or|but|because|so|then|if|um+|uh+|erm+|hmm+|hold on|wait))$",
        re.ASCII | re.IGNORECASE,
    )
    _intent = re.compile(
        r"(?:好的|不用了|转人工|再见"
        r"|\b(?:ok(?:ay)?|no thanks|no thank you|transfer to (?:a human|an agent)|(?:good)?bye))$",
        re.ASCII | re.IGNORECASE,
    )

    def __init__(
        self,
        *,
        short_wait_ms: int = 240,
        hesitation_wait_ms: int = 800,
        max_pause_ms: int = 1400,
    ) -> None:
        _positive_ms(short_wait_ms, "short_wait_ms")
        _positive_ms(hesitation_wait_ms, "hesitation_wait_ms")
        _positive_ms(max_pause_ms, "max_pause_ms")
        if not short_wait_ms <= hesitation_wait_ms <= max_pause_ms:
            raise ValueError("expected short_wait_ms <= hesitation_wait_ms <= max_pause_ms")
        self.short_wait_ms = short_wait_ms
        self.hesitation_wait_ms = hesitation_wait_ms
        self.max_pause_ms = max_pause_ms

    def wait_ms(self, transcript: TranscriptFrame | None) -> int:
        if transcript is None or transcript.confidence < 0.5:
            return self.max_pause_ms
        text = transcript.text.strip().rstrip("\"'”’）)」』").rstrip()
        if not text:
            return self.max_pause_ms
        terminal = ".!?。！？"
        stem = text.rstrip(terminal).rstrip()
        if text.endswith(
            ("...", "…", ",", "，", "、", ":", "：", ";", "；")
        ) or self._hesitation.search(stem):
            return self.hesitation_wait_ms
        if text[-1] in terminal or self._intent.search(text) or transcript.is_final:
            return self.short_wait_ms
        return self.max_pause_ms

    def is_endpoint(self, transcript: TranscriptFrame | None, silence_ms: float) -> bool:
        return silence_ms >= self.wait_ms(transcript)


class VoiceTurnBargeInEngine:
    """One synchronous call. Incoming audio advances the outbound playout clock."""

    def __init__(
        self,
        *,
        vad: AcousticVAD | None = None,
        detector: SmartTurnDetector | None = None,
        barge_in_min_speech_ms: int = 160,
    ) -> None:
        _positive_ms(barge_in_min_speech_ms, "barge_in_min_speech_ms")
        self.vad = vad or AcousticVAD()
        self.detector = detector or SmartTurnDetector()
        self.barge_in_min_speech_ms = barge_in_min_speech_ms
        self.state: TurnState = "listening"
        self.now_ms = 0.0
        self._transcript: TranscriptFrame | None = None
        self._silence_ms = 0.0
        self._queue: deque[TTSAudioChunkFrame] = deque()
        self._agent_start_ms = self._chunk_end_ms = 0.0
        self.cancelled_tts_ids: set[str] = set()
        self.barge_in_latencies_ms: list[float] = []
        self.end_of_turn_latencies_ms: list[float] = []

    @property
    def queued_frames(self) -> int:
        return len(self._queue)

    @property
    def active_tts_id(self) -> str | None:
        return self._queue[0].tts_id if self._queue else None

    def _transition(self, state: TurnState) -> TurnStateFrame:
        self.state = state
        wait = self.detector.wait_ms(self._transcript) if state == "pause_wait" else None
        if state in ("end_of_turn", "agent_speaking"):
            self._transcript = None
        return TurnStateFrame(state, self.now_ms, wait)

    def _enqueue(self, chunk: TTSAudioChunkFrame) -> list[OutputFrame]:
        # A producer may still have in-flight chunks after receiving the cancellation.
        if chunk.tts_id in self.cancelled_tts_ids:
            return []
        if self._queue:
            if chunk.tts_id != self.active_tts_id:
                raise ValueError("only one TTS stream can play at a time")
            if chunk.seq <= self._queue[-1].seq:
                raise ValueError("TTS chunks must arrive in increasing sequence order")
            self._queue.append(chunk)
            return []
        self._queue.append(chunk)
        self._agent_start_ms = self.now_ms
        self._chunk_end_ms = self.now_ms + chunk.duration_ms
        return [self._transition("agent_speaking")]

    def _advance_playout(self, end_ms: float) -> list[OutputFrame]:
        events: list[OutputFrame] = []
        while self._queue and self._chunk_end_ms <= end_ms:
            self._queue.popleft()
            if self._queue:
                self._chunk_end_ms += self._queue[0].duration_ms
            else:
                self.now_ms = self._chunk_end_ms
                events.append(self._transition("listening"))
        self.now_ms = end_ms
        return events

    def _check_interruption(self, vad: VADFrame) -> list[OutputFrame]:
        # Count only contiguous voiced audio overlapping this particular playout.
        overlap = min(vad.speech_ms, self.now_ms - self._agent_start_ms)
        if overlap < self.barge_in_min_speech_ms:
            return []
        tts_id = self._queue[0].tts_id
        event = InterruptionFrame(self.now_ms, len(self._queue), tts_id, overlap)
        self.cancelled_tts_ids.add(tts_id)
        self._queue.clear()
        self.barge_in_latencies_ms.append(overlap)
        return [event, self._transition("interrupted"), self._transition("user_speaking")]

    def _check_endpoint(self) -> list[OutputFrame]:
        if self.state == "pause_wait" and self.detector.is_endpoint(
            self._transcript, self._silence_ms
        ):
            self.end_of_turn_latencies_ms.append(self._silence_ms)
            return [self._transition("end_of_turn")]
        return []

    def process(self, frame: InputFrame) -> list[OutputFrame]:
        """Consume one input, returning all resulting events in delivery order."""
        if isinstance(frame, TTSAudioChunkFrame):
            return self._enqueue(frame)
        if isinstance(frame, TranscriptFrame):
            previous_wait = self.detector.wait_ms(self._transcript)
            self._transcript = frame
            if self.state == "pause_wait" and previous_wait != self.detector.wait_ms(frame):
                return self._check_endpoint() or [self._transition("pause_wait")]
            return []
        if not isinstance(frame, AudioFrame):
            raise TypeError("expected audio, transcript or TTS chunk")

        vad = self.vad.process(frame)
        self._silence_ms = vad.silence_ms
        events = self._advance_playout(frame.end_ms)
        events.append(vad)
        if self._queue:
            events.extend(self._check_interruption(vad))
            return events

        if vad.is_speech and vad.speech_ms and self.state != "user_speaking":
            events.append(self._transition("user_speaking"))
        elif self.state == "user_speaking" and vad.silence_ms >= self.vad.min_silence_ms:
            events.append(self._transition("pause_wait"))
        events.extend(self._check_endpoint())
        return events

    def stream(self, frames: Iterable[InputFrame]) -> Iterator[OutputFrame]:
        for frame in frames:
            yield from self.process(frame)


def synthetic_pcm(
    kind: str,
    duration_ms: int,
    *,
    sample_rate: int = 16000,
    timestamp_ms: float = 0,
    frame_ms: int = 20,
    seed: int = 42,
    amplitude: float = 0.45,
) -> Iterator[AudioFrame]:
    """Generate packetized silence, a continuous-phase tone, noise or a 5 ms click."""
    _check_rate(sample_rate)
    _positive_ms(duration_ms, "duration_ms")
    _positive_ms(frame_ms, "frame_ms")
    if not 0 <= amplitude <= 1:
        raise ValueError("amplitude must be in [0, 1]")
    if kind not in ("silence", "speech", "noise", "noisy_click"):
        raise ValueError(f"unknown PCM kind: {kind}")

    rng = random.Random(seed)
    peak = round(32767 * amplitude)
    step = math.tau * rng.randint(180, 260) / sample_rate
    per_ms = sample_rate // 1000
    for offset in range(0, duration_ms, frame_ms):
        start = offset * per_ms
        count = min(frame_ms, duration_ms - offset) * per_ms
        indices = range(start, start + count)
        pcm: bytes | list[int]
        if kind == "silence":
            pcm = bytes(count * 2)
        elif kind == "speech":
            pcm = [round(peak * math.sin(step * i)) for i in indices]
        elif kind == "noise":
            pcm = [rng.randint(-peak, peak) for _ in indices]
        else:
            pcm = [
                rng.randint(-peak, peak) if i < 5 * per_ms else rng.randint(-24, 24)
                for i in indices
            ]
        yield AudioFrame(pcm, sample_rate, timestamp_ms + offset)


def scenario_frames(
    scenario: str = "bargein",
    *,
    sample_rate: int = 16000,
    seed: int = 42,
    frame_ms: int = 20,
) -> Iterator[InputFrame]:
    """Generate a complete call fragment, including ASR updates and outbound chunks."""
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario: {scenario}")
    _check_rate(sample_rate)
    _positive_ms(frame_ms, "frame_ms")
    if scenario in ("bargein", "noisy_click"):
        for seq in range(16):
            yield TTSAudioChunkFrame("greeting", seq, 100)

    timeline: list[tuple[str, int] | TranscriptFrame] = [("silence", 200)]
    if scenario == "noisy_click":
        timeline.append(("noisy_click", 20))
    else:
        timeline.append(("speech", 360))
        if scenario == "hesitation":
            timeline.extend(
                [
                    TranscriptFrame("嗯...", False, 0.95),
                    ("silence", 400),
                    ("speech", 320),
                ]
            )
        text = "转人工" if scenario == "bargein" else "好的。"
        timeline.append(TranscriptFrame(text, True, 0.98))
    timeline.append(("silence", 1500))

    start = 0
    for item in timeline:
        if isinstance(item, TranscriptFrame):
            yield item
            continue
        kind, duration = item
        yield from synthetic_pcm(
            kind,
            duration,
            sample_rate=sample_rate,
            timestamp_ms=start,
            frame_ms=frame_ms,
            seed=seed + start,
        )
        start += duration


def simulate_bargein(
    scenario: str = "bargein",
    *,
    sample_rate: int = 16000,
    seed: int = 42,
) -> dict:
    engine = VoiceTurnBargeInEngine()
    changes = []
    interruption = None
    audio_frames = speech_frames = 0
    for event in engine.stream(scenario_frames(scenario, sample_rate=sample_rate, seed=seed)):
        if isinstance(event, VADFrame):
            audio_frames += 1
            speech_frames += event.is_speech
        elif isinstance(event, TurnStateFrame):
            changes.append(asdict(event))
        else:
            interruption = event
    return {
        "scenario": scenario,
        "sample_rate": sample_rate,
        "seed": seed,
        "duration_ms": engine.now_ms,
        "audio_frames": audio_frames,
        "speech_frames": speech_frames,
        "state_changes": changes,
        "final_state": engine.state,
        "queued_frames": engine.queued_frames,
        "trigger_ms": interruption.trigger_ms if interruption else None,
        "cancelled_tts_id": interruption.cancelled_tts_id if interruption else None,
        "flushed_frames": interruption.flushed_frames if interruption else 0,
        "barge_in_latency_ms": interruption.barge_in_latency_ms if interruption else None,
        "end_of_turn_latency_ms": (
            engine.end_of_turn_latencies_ms[-1] if engine.end_of_turn_latencies_ms else None
        ),
    }


def latency_percentiles(values: Iterable[float]) -> dict[str, float]:
    """Nearest-rank percentiles of observed latencies in milliseconds."""
    ordered = sorted(values)
    if not ordered or any(v < 0 or not math.isfinite(v) for v in ordered):
        raise ValueError("expected nonempty finite nonnegative latencies")
    return {f"p{p}": ordered[math.ceil(p * len(ordered) / 100) - 1] for p in (50, 95)}


def benchmark_turn(runs: int = 200, seed: int = 42) -> dict:
    """Measure packet-boundary latency in simulated media time, independent of CPU speed."""
    if type(runs) is not int or runs <= 0:
        raise ValueError("runs must be a positive integer")
    rng = random.Random(seed)
    interruptions: list[float] = []
    endpoints: list[float] = []
    for _ in range(runs):
        engine = VoiceTurnBargeInEngine()
        frames = scenario_frames(
            "bargein",
            sample_rate=rng.choice(SAMPLE_RATES),
            seed=rng.getrandbits(32),
            frame_ms=rng.choice((10, 15, 20, 25, 30)),
        )
        for frame in frames:
            engine.process(frame)
            if engine.state == "end_of_turn":
                break
        interruptions.extend(engine.barge_in_latencies_ms)
        endpoints.extend(engine.end_of_turn_latencies_ms)
    return {
        "runs": runs,
        "seed": seed,
        "interruptions": len(interruptions),
        "end_of_turns": len(endpoints),
        "barge_in_latency_ms": latency_percentiles(interruptions),
        "end_of_turn_latency_ms": latency_percentiles(endpoints),
    }


def analyze_vad(energy_db: float = -35, min_speech_ms: int = 120) -> dict:
    """Run a fixed, labeled acoustic probe through the requested VAD configuration."""
    vad = AcousticVAD(energy_db=energy_db, min_speech_ms=min_speech_ms)
    segments = []
    start = 0
    onset = None
    for kind, duration in [
        ("noise", 400),
        ("noisy_click", 20),
        ("silence", 180),
        ("speech", 500),
        ("silence", 300),
    ]:
        frames = [
            vad.process(packet)
            for packet in synthetic_pcm(
                kind,
                duration,
                timestamp_ms=start,
                amplitude=0.01 if kind == "noise" else 0.45,
            )
        ]
        if kind == "speech":
            onset = next((v.timestamp_ms - start for v in frames if v.is_speech), None)
        segments.append(
            {
                "kind": kind,
                "start_ms": start,
                "frames": len(frames),
                "speech_frames": sum(v.is_speech for v in frames),
                "peak_dbfs": round(max(v.energy_dbfs for v in frames), 2),
                "mean_zcr": round(sum(v.zcr for v in frames) / len(frames), 4),
                "noise_floor_dbfs": round(vad.noise_floor_dbfs, 2),
            }
        )
        start += duration
    return {
        "energy_db": energy_db,
        "min_speech_ms": min_speech_ms,
        "detection_latency_ms": onset,
        "segments": segments,
    }


def _print_report(report: dict) -> None:
    for key, value in report.items():
        if isinstance(value, list):
            print(key.replace("_", " "))
            for row in value:
                print("  " + "  ".join(f"{k}={v}" for k, v in row.items() if v is not None))
        else:
            if isinstance(value, dict):
                value = "  ".join(f"{k}={v}" for k, v in value.items())
            print(f"{key.replace('_', ' ')} = {value if value is not None else '-'}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    simulate = commands.add_parser("simulate-bargein", help="replay a synthetic call")
    simulate.add_argument(
        "--scenario", choices=SCENARIOS, default="bargein", help="call fragment (default bargein)"
    )
    simulate.add_argument(
        "--sample-rate",
        type=int,
        choices=SAMPLE_RATES,
        default=16000,
        help="mono PCM rate in Hz (default 16000)",
    )
    simulate.add_argument("--seed", type=int, default=42, help="signal seed (default 42)")
    simulate.set_defaults(run=simulate_bargein)
    benchmark = commands.add_parser("benchmark-turn", help="measure media-time p50 and p95")
    benchmark.add_argument("--runs", type=int, default=200, help="overlap trials (default 200)")
    benchmark.add_argument("--seed", type=int, default=42, help="trial seed (default 42)")
    benchmark.set_defaults(run=benchmark_turn)
    analyze = commands.add_parser("analyze-vad", help="inspect VAD on a labeled signal")
    analyze.add_argument(
        "--energy-db", type=float, default=-35, help="minimum RMS in dBFS (default -35)"
    )
    analyze.add_argument(
        "--min-speech-ms",
        type=int,
        default=120,
        help="voiced duration needed for onset (default 120)",
    )
    analyze.set_defaults(run=analyze_vad)
    for command in (simulate, benchmark, analyze):
        command.add_argument("--json", action="store_true", help="emit one JSON object")

    args = vars(parser.parse_args(argv))
    run = args.pop("run")
    as_json = args.pop("json")
    try:
        report = run(**args)
    except ValueError as exc:
        parser.error(str(exc))
    if as_json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False))
    else:
        _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
