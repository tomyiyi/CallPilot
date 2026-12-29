"""Offline tests of the audio, ASR, playout and command-line contracts."""

import json
import math
import random
import subprocess
import sys
from pathlib import Path

import pytest

import voice_turn_bargein_engine as vt

SCRIPT = Path(vt.__file__).resolve()


def feed(engine, kind, duration, **kwargs):
    packets = vt.synthetic_pcm(kind, duration, timestamp_ms=engine.now_ms, **kwargs)
    return list(engine.stream(packets))


def enqueue(engine, count=10, tts_id="intro", duration=100):
    return list(engine.stream(vt.TTSAudioChunkFrame(tts_id, seq, duration) for seq in range(count)))


def states(events):
    return [event.state for event in events if isinstance(event, vt.TurnStateFrame)]


def asr(text, final=True, confidence=0.98):
    return vt.TranscriptFrame(text, final, confidence)


def test_pcm_int16_little_endian_snapshot_and_submillisecond_duration():
    samples = [-32768, -1, 0, 32767]
    frame = vt.AudioFrame(samples, 8000, 10)
    samples.clear()
    assert frame.pcm == b"\x00\x80\xff\xff\x00\x00\xff\x7f"
    assert vt.AudioFrame(frame.pcm, 8000, 10) == frame
    assert frame.samples == (-32768, -1, 0, 32767)
    assert frame.duration_ms == 0.5
    assert frame.end_ms == 10.5


@pytest.mark.parametrize("pcm", [b"\x01", [1.1], [-32769], [32768]])
def test_rejects_invalid_pcm(pcm):
    with pytest.raises(ValueError):
        vt.AudioFrame(pcm, 16000, 0)


@pytest.mark.parametrize("rate", [8000, 16000])
@pytest.mark.parametrize("pcm", [b"", [], ()])
def test_empty_pcm_is_rejected_before_rms_division(rate, pcm):
    with pytest.raises(ValueError, match="nonempty PCM16"):
        vt.AudioFrame(pcm, rate, 0)


@pytest.mark.parametrize("rate", [8000, 16000])
def test_single_sample_and_all_zero_packets_have_finite_silence_metrics(rate):
    engine = vt.VoiceTurnBargeInEngine()
    # One sample has no adjacent pairs for ZCR. Longer packets have zero RMS.
    elapsed = 0.0
    for count in (1, rate // 100, rate // 50, 3 * rate // 100):
        for pcm in ([0] * count, bytes(2 * count)):
            (vad,) = engine.process(vt.AudioFrame(pcm, rate, elapsed))
            elapsed += count * 1000 / rate
            assert vad.timestamp_ms == vad.silence_ms == elapsed
            assert vad.energy_dbfs == -120
            assert vad.zcr == vad.speech_prob == vad.speech_ms == 0
            assert math.isfinite(vad.noise_floor_dbfs)
            assert math.isfinite(vad.threshold_dbfs)
            assert not vad.is_speech
    assert engine.state == "listening"


@pytest.mark.parametrize(
    "rate, timestamp",
    [
        (44100, 0),
        (8000, -1),
        (16000, float("nan")),
        (16000, math.inf),
    ],
)
def test_rejects_invalid_audio_metadata(rate, timestamp):
    with pytest.raises(ValueError):
        vt.AudioFrame([0], rate, timestamp)


@pytest.mark.parametrize(
    "factory, options",
    [
        (vt.AcousticVAD, {"energy_db": 1}),
        (vt.AcousticVAD, {"energy_db": math.nan}),
        (vt.AcousticVAD, {"min_speech_ms": 0}),
        (vt.AcousticVAD, {"min_silence_ms": -20}),
        (vt.SmartTurnDetector, {"short_wait_ms": 801}),
        (vt.SmartTurnDetector, {"hesitation_wait_ms": 1500}),
        (vt.SmartTurnDetector, {"max_pause_ms": 0}),
        (vt.VoiceTurnBargeInEngine, {"barge_in_min_speech_ms": -1}),
        (vt.TTSAudioChunkFrame, {"tts_id": " ", "seq": 0, "duration_ms": 20}),
        (vt.TTSAudioChunkFrame, {"tts_id": "a", "seq": -1, "duration_ms": 20}),
        (vt.TTSAudioChunkFrame, {"tts_id": "a", "seq": 0, "duration_ms": 0}),
        (asr, {"text": "hello", "confidence": 1.1}),
    ],
)
def test_invalid_configuration_and_metadata(factory, options):
    with pytest.raises(ValueError):
        factory(**options)


def test_known_rms_zero_crossings_and_silence():
    vad = vt.AcousticVAD()
    result = vad.process(vt.AudioFrame([16384] * 4 + [-16384] * 4, 8000, 0))
    assert result.energy_dbfs == pytest.approx(20 * math.log10(0.5))
    assert result.zcr == pytest.approx(1 / 7)
    assert result.speech_prob == 1
    through_zero = vad.process(vt.AudioFrame([-1, 0, 0, 1, 1, 0, 1], 8000, 1))
    assert through_zero.zcr == pytest.approx(1 / 6)
    silent = vad.process(vt.AudioFrame(bytes(320), 8000, 2))
    assert silent.energy_dbfs == -120
    assert silent.zcr == silent.speech_prob == 0
    assert not silent.is_speech


@pytest.mark.parametrize("rate", [8000, 16000])
@pytest.mark.parametrize("packet_ms", [10, 20, 30])
def test_vad_consecutive_onset_and_hangover_in_media_time(rate, packet_ms):
    vad = vt.AcousticVAD(min_speech_ms=120, min_silence_ms=60)
    speech = [
        vad.process(f)
        for f in vt.synthetic_pcm(
            "speech",
            120,
            frame_ms=packet_ms,
            sample_rate=rate,
        )
    ]
    assert not any(f.is_speech for f in speech[:-1])
    assert speech[-1].is_speech
    assert speech[-1].speech_ms == speech[-1].timestamp_ms == 120
    assert all(0.5 <= f.speech_prob <= 1 for f in speech)
    silence = [
        vad.process(f)
        for f in vt.synthetic_pcm(
            "silence",
            60,
            timestamp_ms=120,
            frame_ms=packet_ms,
            sample_rate=rate,
        )
    ]
    assert all(f.is_speech and f.speech_ms == 0 for f in silence[:-1])
    assert not silence[-1].is_speech
    assert silence[-1].silence_ms == 60


@pytest.mark.parametrize(
    "packet_ms, samples_8k, samples_16k, trigger_ms, pause_ms",
    [(10, 80, 160, 160, 280), (20, 160, 320, 160, 280), (30, 240, 480, 180, 300)],
)
def test_8k_and_16k_packet_lengths_and_decision_boundaries(
    packet_ms, samples_8k, samples_16k, trigger_ms, pause_ms
):
    timelines = {}
    for rate, count in ((8000, samples_8k), (16000, samples_16k)):
        engine = vt.VoiceTurnBargeInEngine()
        enqueue(engine)
        speech = list(vt.synthetic_pcm("speech", 180, sample_rate=rate, frame_ms=packet_ms))
        assert len(speech) == 180 // packet_ms
        for index, packet in enumerate(speech):
            assert len(packet.samples) == count
            assert len(packet.pcm) == 2 * count
            assert packet.duration_ms == packet_ms
            assert packet.end_ms == (index + 1) * packet_ms

        events = list(engine.stream(speech))
        events += engine.process(asr("好的"))
        events += feed(engine, "silence", 240, sample_rate=rate, frame_ms=packet_ms)
        decisions = [e for e in events if isinstance(e, vt.VADFrame)]
        assert [v.timestamp_ms for v in decisions if v.is_speech] == list(
            range(120, pause_ms, packet_ms)
        )
        timelines[rate] = [e for e in events if not isinstance(e, vt.VADFrame)]

    # The 30 ms case crosses both the 160 ms interruption and 100 ms release
    # thresholds between packets. The first eligible packet ends at 180/300 ms.
    expected = [
        vt.InterruptionFrame(trigger_ms, 9, "intro", trigger_ms),
        vt.TurnStateFrame("interrupted", trigger_ms),
        vt.TurnStateFrame("user_speaking", trigger_ms),
        vt.TurnStateFrame("pause_wait", pause_ms, 240),
        vt.TurnStateFrame("end_of_turn", 420),
    ]
    assert timelines[8000] == timelines[16000] == expected


@pytest.mark.parametrize("rate", [8000, 16000])
def test_loud_click_white_noise_dc_and_separate_short_bursts_are_rejected(rate):
    engine = vt.VoiceTurnBargeInEngine()
    events = feed(engine, "noisy_click", 20, sample_rate=rate, amplitude=1)
    assert events[0].energy_dbfs > -20
    events += feed(engine, "noise", 300, sample_rate=rate, amplitude=0.2)
    events += engine.process(vt.AudioFrame([20000] * rate, rate, 320))
    for _ in range(3):
        events += feed(engine, "speech", 100, sample_rate=rate)
        events += feed(engine, "silence", 20, sample_rate=rate)
    assert all(isinstance(f, vt.VADFrame) and not f.is_speech for f in events)
    assert engine.state == "listening"


def test_noise_floor_rejects_weak_tone_above_static_threshold_and_freezes_on_speech():
    vad = vt.AcousticVAD()
    initial = vad.noise_floor_dbfs
    for packet in vt.synthetic_pcm("noise", 2400, amplitude=0.03):
        assert not vad.process(packet).is_speech
    assert vad.noise_floor_dbfs > initial + 20
    faint = next(vt.synthetic_pcm("speech", 20, amplitude=0.04, timestamp_ms=2400))
    weak = vad.process(faint)
    assert vad.energy_db < weak.energy_dbfs < weak.threshold_dbfs
    assert weak.speech_ms == 0
    before = vad.noise_floor_dbfs
    for packet in vt.synthetic_pcm("speech", 200, timestamp_ms=2420):
        strong = vad.process(packet)
    assert strong.is_speech
    assert vad.noise_floor_dbfs == before


def test_overlaps_raise_without_mutation_and_timestamp_gaps_break_evidence():
    engine = vt.VoiceTurnBargeInEngine()
    feed(engine, "speech", 100)
    with pytest.raises(ValueError, match="chronological"):
        engine.process(next(vt.synthetic_pcm("speech", 20, timestamp_ms=90)))
    assert engine.now_ms == 100
    events = engine.process(next(vt.synthetic_pcm("speech", 20, timestamp_ms=200)))
    assert events[0].speech_ms == 20
    assert engine.state == "listening"
    assert states(feed(engine, "speech", 100)) == ["user_speaking"]


@pytest.mark.parametrize(
    "text",
    [
        "嗯...",
        "嗯嗯……",
        "那个",
        "等一下。",
        "我想问，",
        "好的,",
        "我想说但是",
        "我需要…",
        "因为",
        "然后",
        "one more thing AND",
        "either one or",
    ],
)
def test_hesitation_overrides_finality_and_punctuation(text):
    detector = vt.SmartTurnDetector()
    transcript = asr(text)
    assert detector.wait_ms(transcript) == 800
    assert not detector.is_endpoint(transcript, 799)
    assert detector.is_endpoint(transcript, 800)


@pytest.mark.parametrize(
    "text",
    [
        "好的",
        "不用了",
        "请转人工",
        "再见",
        "明白了。",
        "“知道了！”",
        "可以吗？",
        "Got it.",
        "Yes!",
        "Ready?",
        "the floor.",
    ],
)
def test_completion_cues_shorten_wait_even_for_interim_asr(text):
    detector = vt.SmartTurnDetector()
    transcript = asr(text, final=False)
    assert detector.wait_ms(transcript) == 240
    assert not detector.is_endpoint(transcript, 239)
    assert detector.is_endpoint(transcript, 240)


@pytest.mark.parametrize(
    "text, wait",
    [
        ("OK，那个", 800),
        ("please 等一下。", 800),
        ("不用了，um", 800),
        ("我想问UH", 800),
        ("好的but", 800),
        ("转人工，hold on!", 800),
        ("OK，呃", 800),
        ("可以，hmm", 800),
        ("好的 wait", 800),
        ("嗯... OK", 240),
        ("那个，no thanks", 240),
        ("嗯，transfer to an agent", 240),
        ("呃，okay", 240),
        ("好Goodbye", 240),
        ("um，好的", 240),
        ("wait，还是不用了", 240),
        ("please转人工", 240),
        ("OK，再见", 240),
    ],
)
def test_mixed_language_last_cue_controls_both_partial_and_final_waits(text, wait):
    detector = vt.SmartTurnDetector()
    for final in (False, True):
        transcript = asr(text, final=final)
        assert detector.wait_ms(transcript) == wait
        assert not detector.is_endpoint(transcript, wait - 1)
        assert detector.is_endpoint(transcript, wait)


@pytest.mark.parametrize("text", ["这个album", "请看book", "我去Thailand", "要看floor"])
def test_english_cues_do_not_match_inside_longer_words(text):
    detector = vt.SmartTurnDetector()
    assert detector.wait_ms(asr(text, final=False)) == detector.max_pause_ms
    assert detector.wait_ms(asr(text)) == detector.short_wait_ms


def test_mixed_language_asr_revision_during_a_pause_can_close_the_turn():
    engine = vt.VoiceTurnBargeInEngine()
    feed(engine, "speech", 160)
    engine.process(asr("好的，um"))
    assert feed(engine, "silence", 100)[-1] == vt.TurnStateFrame("pause_wait", 260, 800)
    assert states(feed(engine, "silence", 160)) == []
    assert engine.process(asr("好的，um... no thanks", final=False)) == [
        vt.TurnStateFrame("end_of_turn", 420)
    ]
    assert engine.end_of_turn_latencies_ms == [260]


@pytest.mark.parametrize(
    "transcript",
    [
        None,
        asr("  "),
        asr("我想", final=False),
        asr("好的。", confidence=0.49),
    ],
)
def test_uncertain_asr_has_hard_pause_limit(transcript):
    detector = vt.SmartTurnDetector(short_wait_ms=100, hesitation_wait_ms=400, max_pause_ms=700)
    assert not detector.is_endpoint(transcript, 699)
    assert detector.is_endpoint(transcript, 700)
    assert detector.is_endpoint(transcript, 900)
    assert detector.wait_ms(asr("明白")) == 100


def test_asr_revision_can_extend_then_immediately_finish_an_existing_pause():
    engine = vt.VoiceTurnBargeInEngine()
    feed(engine, "speech", 200)
    engine.process(asr("好的"))
    assert feed(engine, "silence", 100)[-1] == vt.TurnStateFrame("pause_wait", 300, 240)
    assert engine.process(asr("好的，但是")) == [vt.TurnStateFrame("pause_wait", 300, 800)]
    assert states(feed(engine, "silence", 300)) == []
    assert engine.process(asr("好的，但是请转人工")) == [vt.TurnStateFrame("end_of_turn", 600)]
    assert engine.end_of_turn_latencies_ms == [400]
    assert not states(feed(engine, "silence", 1600))


def test_next_turn_has_no_stale_asr_and_wait_includes_vad_hangover():
    engine = vt.VoiceTurnBargeInEngine()
    for turn, wait in enumerate((240, 1400)):
        assert states(feed(engine, "speech", 120)) == ["user_speaking"]
        if turn == 0:
            engine.process(asr("好的。"))
        assert states(feed(engine, "silence", wait - 20)) == ["pause_wait"]
        assert states(feed(engine, "silence", 20)) == ["end_of_turn"]
    assert engine.end_of_turn_latencies_ms == [240, 1400]


def test_resumed_audio_before_deadline_prevents_endpoint_during_onset_debounce():
    engine = vt.VoiceTurnBargeInEngine()
    feed(engine, "speech", 200)
    engine.process(asr("再见"))
    feed(engine, "silence", 220)
    assert not states(feed(engine, "speech", 100))
    assert states(feed(engine, "speech", 20)) == ["user_speaking"]
    assert engine.end_of_turn_latencies_ms == []


def test_interrupts_on_exact_boundary_flushes_unplayed_chunks_and_blocks_late_audio():
    engine = vt.VoiceTurnBargeInEngine()
    assert enqueue(engine) == [vt.TurnStateFrame("agent_speaking", 0)]
    assert engine.active_tts_id == "intro"
    feed(engine, "silence", 200)
    assert engine.queued_frames == 8
    before = feed(engine, "speech", 140)
    assert all(isinstance(e, vt.VADFrame) for e in before)
    assert before[-1].is_speech
    assert engine.state == "agent_speaking"
    assert engine.queued_frames == 7
    trigger = feed(engine, "speech", 20)
    assert trigger[1:] == [
        vt.InterruptionFrame(360, 7, "intro", 160),
        vt.TurnStateFrame("interrupted", 360),
        vt.TurnStateFrame("user_speaking", 360),
    ]
    assert engine.queued_frames == 0
    assert engine.active_tts_id is None
    assert engine.cancelled_tts_ids == {"intro"}
    assert not engine.process(vt.TTSAudioChunkFrame("intro", 10, 100))
    assert not states(feed(engine, "speech", 240))
    assert engine.state == "user_speaking"
    assert engine.queued_frames == 0
    assert engine.barge_in_latencies_ms == [160]
    engine.process(asr("不用了"))
    feed(engine, "silence", 240)
    assert states(enqueue(engine, tts_id="goodbye")) == ["agent_speaking"]
    engine.process(vt.TTSAudioChunkFrame("intro", 11, 100))
    assert engine.active_tts_id == "goodbye"
    assert engine.queued_frames == 10
    assert states(feed(engine, "speech", 160)) == ["interrupted", "user_speaking"]
    assert engine.cancelled_tts_ids == {"intro", "goodbye"}
    assert engine.barge_in_latencies_ms == [160, 160]


@pytest.mark.parametrize("rate", [8000, 16000])
def test_three_immediate_interruptions_in_one_call_reject_all_late_chunks(rate):
    engine = vt.VoiceTurnBargeInEngine()
    ids = ("greeting", "follow-up", "closing")
    # No silence, VAD reset or end-of-turn between responses. Each stream must
    # still get its own 160 ms of overlap before being interrupted.
    speech = vt.synthetic_pcm("speech", 480, sample_rate=rate, frame_ms=20)
    for index, tts_id in enumerate(ids):
        start = index * 160
        assert enqueue(engine, count=12, tts_id=tts_id, duration=40) == [
            vt.TurnStateFrame("agent_speaking", start)
        ]
        for old_id in ids[:index]:
            assert engine.process(vt.TTSAudioChunkFrame(old_id, 99, 40)) == []
        assert engine.active_tts_id == tts_id
        assert engine.queued_frames == 12
        for _ in range(7):
            (vad,) = engine.process(next(speech))
            assert isinstance(vad, vt.VADFrame)
        assert engine.queued_frames == 9
        assert engine.state == "agent_speaking"
        trigger = start + 160
        assert engine.process(next(speech))[1:] == [
            vt.InterruptionFrame(trigger, 8, tts_id, 160),
            vt.TurnStateFrame("interrupted", trigger),
            vt.TurnStateFrame("user_speaking", trigger),
        ]
        assert engine.cancelled_tts_ids == set(ids[: index + 1])
        for cancelled in ids[: index + 1]:
            assert engine.process(vt.TTSAudioChunkFrame(cancelled, 100, 40)) == []
        assert engine.queued_frames == 0
        assert engine.active_tts_id is None
        assert engine.state == "user_speaking"
    assert engine.barge_in_latencies_ms == [160, 160, 160]
    engine.process(asr("再见"))
    assert states(feed(engine, "silence", 240, sample_rate=rate)) == ["pause_wait", "end_of_turn"]
    assert engine.queued_frames == 0


def test_hangover_and_disjoint_bursts_never_count_toward_contiguous_overlap():
    engine = vt.VoiceTurnBargeInEngine()
    enqueue(engine)
    feed(engine, "speech", 140)
    gap = feed(engine, "silence", 40)
    assert gap[-1].is_speech and gap[-1].speech_ms == 0
    feed(engine, "speech", 140)
    assert engine.state == "agent_speaking"
    assert not engine.barge_in_latencies_ms
    assert states(feed(engine, "speech", 20)) == ["interrupted", "user_speaking"]
    assert engine.barge_in_latencies_ms == [160]


def test_barge_in_threshold_can_precede_regular_vad_onset():
    engine = vt.VoiceTurnBargeInEngine(barge_in_min_speech_ms=40)
    enqueue(engine)
    result = feed(engine, "speech", 40)
    assert not result[1].is_speech
    assert result[2] == vt.InterruptionFrame(40, 10, "intro", 40)
    engine.process(asr("好的"))
    assert states(feed(engine, "silence", 240)) == ["pause_wait", "end_of_turn"]


def test_only_overlap_with_current_agent_audio_counts():
    engine = vt.VoiceTurnBargeInEngine(barge_in_min_speech_ms=125)
    feed(engine, "speech", 100)
    enqueue(engine)
    assert not states(feed(engine, "speech", 120))
    events = feed(engine, "speech", 20)
    assert events[1] == vt.InterruptionFrame(240, 9, "intro", 140)
    assert engine.barge_in_latencies_ms == [140]


def test_queue_draining_at_threshold_has_nothing_left_to_cancel():
    engine = vt.VoiceTurnBargeInEngine()
    enqueue(engine, count=2, duration=80)
    events = feed(engine, "speech", 160)
    assert states(events) == ["listening", "user_speaking"]
    assert not engine.cancelled_tts_ids
    assert not engine.barge_in_latencies_ms
    assert engine.queued_frames == 0


def test_tts_playout_uses_chunk_durations_and_rejects_mixed_or_reordered_streams():
    engine = vt.VoiceTurnBargeInEngine()
    enqueue(engine, count=2, duration=15)
    engine.process(vt.TTSAudioChunkFrame("intro", 2, 23))
    with pytest.raises(ValueError, match="one TTS"):
        engine.process(vt.TTSAudioChunkFrame("other", 0, 50))
    with pytest.raises(ValueError, match="sequence"):
        engine.process(vt.TTSAudioChunkFrame("intro", 1, 20))
    feed(engine, "silence", 40)
    assert engine.queued_frames == 1
    assert feed(engine, "silence", 20)[0] == vt.TurnStateFrame("listening", 53)
    assert engine.queued_frames == 0
    assert engine.active_tts_id is None


def test_synthetic_pcm_is_seeded_keeps_global_rng_and_emits_final_short_packet():
    before = random.getstate()
    for kind in ("speech", "noise", "noisy_click"):
        frames = list(vt.synthetic_pcm(kind, 45, seed=7, timestamp_ms=80))
        assert frames == list(vt.synthetic_pcm(kind, 45, seed=7, timestamp_ms=80))
        assert frames != list(vt.synthetic_pcm(kind, 45, seed=8, timestamp_ms=80))
        assert [f.timestamp_ms for f in frames] == [80, 100, 120]
        assert [f.duration_ms for f in frames] == [20, 20, 5]
    assert random.getstate() == before


@pytest.mark.parametrize("rate", [8000, 16000])
@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("normal", ["user_speaking", "pause_wait", "end_of_turn"]),
        (
            "hesitation",
            [
                "user_speaking",
                "pause_wait",
                "user_speaking",
                "pause_wait",
                "end_of_turn",
            ],
        ),
        (
            "bargein",
            [
                "agent_speaking",
                "interrupted",
                "user_speaking",
                "pause_wait",
                "end_of_turn",
            ],
        ),
        ("noisy_click", ["agent_speaking", "listening"]),
    ],
)
def test_simulations_are_deterministic_at_both_rates(rate, scenario, expected):
    result = vt.simulate_bargein(scenario, sample_rate=rate, seed=7)
    assert result == vt.simulate_bargein(scenario, sample_rate=rate, seed=7)
    changes = result["state_changes"]
    assert [event["state"] for event in changes] == expected
    assert result["final_state"] == expected[-1]
    assert not result["queued_frames"]
    if scenario == "bargein":
        assert result["flushed_frames"] == 13
        assert result["cancelled_tts_id"] == "greeting"
        assert result["trigger_ms"] == 360
        assert result["barge_in_latency_ms"] == 160
    else:
        assert result["barge_in_latency_ms"] is None
        assert not result["flushed_frames"]
        assert result["cancelled_tts_id"] is None
    if scenario == "noisy_click":
        assert result["speech_frames"] == 0
        assert result["end_of_turn_latency_ms"] is None
    elif scenario == "hesitation":
        assert [e["wait_ms"] for e in changes if e["state"] == "pause_wait"] == [800, 240]
        assert changes[-1]["timestamp_ms"] == 1520
    else:
        assert changes[-1]["timestamp_ms"] == 800


def test_nearest_rank_latency_percentiles_are_observed_values():
    assert vt.latency_percentiles(reversed(range(1, 101))) == {"p50": 50, "p95": 95}
    assert vt.latency_percentiles([500, 100, 160, 120]) == {"p50": 120, "p95": 500}
    assert vt.latency_percentiles([160]) == {"p50": 160, "p95": 160}


@pytest.mark.parametrize("latencies", [[], [-1], [math.nan], [math.inf]])
def test_invalid_latency_inputs(latencies):
    with pytest.raises(ValueError):
        vt.latency_percentiles(latencies)


def test_benchmark_observes_every_trigger_and_actual_packet_boundaries():
    report = vt.benchmark_turn()
    assert report["runs"] == report["end_of_turns"] == report["interruptions"] == 200
    assert report["barge_in_latency_ms"] == {"p50": 165, "p95": 180}
    assert report["end_of_turn_latency_ms"] == {"p50": 240, "p95": 250}
    assert vt.benchmark_turn(17, 4) == vt.benchmark_turn(17, 4)


def test_analyze_vad_reflects_real_timing_and_energy_settings():
    report = vt.analyze_vad(min_speech_ms=125)
    assert report["detection_latency_ms"] == 140
    noise, click, quiet, speech, tail = report["segments"]
    assert noise["speech_frames"] == click["speech_frames"] == quiet["speech_frames"] == 0
    assert click["peak_dbfs"] > report["energy_db"]
    assert speech["speech_frames"] == 19
    assert tail["speech_frames"] == 4
    assert vt.analyze_vad(energy_db=-1)["detection_latency_ms"] is None


def cli(*args):
    # No site packages available to the engine, even in a pytest environment.
    return subprocess.run(
        [sys.executable, "-B", "-S", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


@pytest.mark.parametrize("scenario", vt.SCENARIOS)
def test_cli_simulate_json(scenario):
    result = cli(
        "simulate-bargein",
        "--scenario",
        scenario,
        "--sample-rate",
        "8000",
        "--seed",
        "19",
        "--json",
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    assert json.loads(result.stdout) == vt.simulate_bargein(scenario, sample_rate=8000, seed=19)


def test_cli_benchmark_and_analysis_json():
    result = cli("benchmark-turn", "--runs", "11", "--seed", "77", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == vt.benchmark_turn(11, 77)
    result = cli("analyze-vad", "--energy-db", "-28", "--min-speech-ms", "80", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == vt.analyze_vad(-28, 80)


@pytest.mark.parametrize(
    "args, fragment",
    [
        (["simulate-bargein"], "state=interrupted"),
        (["benchmark-turn", "--runs", "2"], "p95="),
        (["analyze-vad"], "kind=noisy_click"),
    ],
)
def test_cli_human_readable_output(args, fragment):
    result = cli(*args)
    assert result.returncode == 0, result.stderr
    assert fragment in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["simulate-bargein", "--scenario", "missing"],
        ["simulate-bargein", "--sample-rate", "44100"],
        ["benchmark-turn", "--runs", "0"],
        ["analyze-vad", "--min-speech-ms", "-10"],
        ["analyze-vad", "--energy-db", "nan"],
    ],
)
def test_cli_errors_are_usage_errors_without_tracebacks(args):
    result = cli(*args)
    assert result.returncode == 2
    assert "error:" in result.stderr
    assert "Traceback" not in result.stderr
    assert not result.stdout
