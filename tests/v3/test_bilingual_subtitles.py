"""Tests for the deterministic bilingual subtitle engine."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import bilingual_subtitles as bs


MODULE = (Path(__file__).resolve().parents[2] / "engine" / "bilingual_subtitles.py")


def chunk(**overrides):
    value = {"id": "s1", "speaker": "caller", "start_ms": 0, "end_ms": 900, "text": "你好", "is_final": False}
    value.update(overrides)
    return value


# Transcript assembler ------------------------------------------------------

def test_chunk_dataclass_properties():
    item = bs.TranscriptChunk("x", "Caller", 1, 2, "hi")
    assert item.id == "x"
    assert item.speaker == "caller"
    assert item.final is False
    assert item.to_dict()["id"] == "x"


def test_chunk_rejects_empty_id():
    with pytest.raises(ValueError):
        bs.TranscriptChunk("", "caller", 0, 1, "x")


def test_chunk_rejects_reverse_time():
    with pytest.raises(ValueError):
        bs.TranscriptChunk("x", "caller", 2, 1, "x")


def test_chunk_rejects_non_string_text():
    with pytest.raises(ValueError):
        bs.TranscriptChunk("x", "caller", 0, 1, 3)  # type: ignore[arg-type]


def test_assembler_emits_partial_then_replacement():
    assembler = bs.StreamingTranscriptAssembler()
    first = assembler.ingest(chunk(text="你"))
    second = assembler.ingest(chunk(text="你好", end_ms=1000))
    assert first.text == "你"
    assert second.text == "你好"
    assert assembler.get("s1").text == "你好"


def test_assembler_suppresses_exact_duplicate():
    assembler = bs.StreamingTranscriptAssembler()
    assert assembler.ingest(chunk()) is not None
    assert assembler.ingest(chunk()) is None


def test_assembler_ignores_after_final():
    assembler = bs.StreamingTranscriptAssembler()
    assert assembler.ingest(chunk(is_final=True)) is not None
    assert assembler.ingest(chunk(text="late", is_final=True)) is None
    assert assembler.get("s1").text == "你好"


def test_assembler_ignores_out_of_order_sequence():
    assembler = bs.StreamingTranscriptAssembler()
    assert assembler.ingest(chunk(text="new", sequence=2)).text == "new"
    assert assembler.ingest(chunk(text="old", sequence=1)) is None
    assert assembler.get("s1").text == "new"


def test_assembler_snapshot_is_timestamp_ordered():
    assembler = bs.StreamingTranscriptAssembler()
    assembler.ingest(chunk(id="late", start_ms=1000, end_ms=1100, text="late"))
    assembler.ingest(chunk(id="early", start_ms=0, end_ms=100, text="early"))
    assert [item.segment_id for item in assembler.segments] == ["early", "late"]


def test_assembler_accepts_common_json_aliases():
    assembler = bs.StreamingTranscriptAssembler()
    item = assembler.push({"segment_id": "z", "speaker_label": "Assistant", "start": 3, "end": 4, "transcript": "ok", "final": True})
    assert item.segment_id == "z"
    assert item.speaker == "assistant"
    assert item.is_final


def test_assembler_fallback_id_is_stable():
    assembler = bs.StreamingTranscriptAssembler()
    assert assembler.ingest({"speaker": "caller", "start": 10, "text": "a"}).segment_id == "caller:10"
    assert assembler.ingest({"speaker": "caller", "start": 10, "text": "ab"}).segment_id == "caller:10"
    assert len(assembler.segments) == 1


def test_assembler_snapshot_and_flush():
    assembler = bs.StreamingTranscriptAssembler()
    assembler.ingest(chunk())
    assembler.ingest(chunk(id="s2", start_ms=900, end_ms=1200, text="bye", is_final=True))
    assert len(assembler.snapshot()) == 2
    assert len(assembler.flush(include_partial=False)) == 1


def test_assembler_reset():
    assembler = bs.StreamingTranscriptAssembler()
    assembler.ingest(chunk())
    assembler.reset()
    assert assembler.segments == ()


# Glossary and number normalisation ----------------------------------------

def test_default_glossary_corrects_chatgpt():
    result = bs.GlossaryNormalizer().normalize("请打开 chat g b t")
    assert result.text == "请打开 ChatGPT"
    assert result.replacements[0].canonical == "ChatGPT"


@pytest.mark.parametrize(
    "heard,canonical",
    [
        ("call pilot", "CallPilot"),
        ("gemini life", "Gemini Live"),
        ("qwen omnie", "Qwen-Omni"),
        ("h f p", "HFP"),
        ("m s b c", "mSBC"),
        ("air pods", "AirPods"),
        ("s f express", "SF Express"),
        ("顺风", "顺丰"),
    ],
)
def test_voice_copilot_default_glossary(heard, canonical):
    assert bs.GlossaryNormalizer().normalize(heard).text == canonical


def test_glossary_is_case_insensitive():
    assert bs.GlossaryNormalizer().normalize("OPENAI").text == "OpenAI"


def test_custom_glossary_and_add_entry():
    normalizer = bs.GlossaryNormalizer({"acme cloud": "AcmeCloud"})
    normalizer.add_entry("acme", "ACME")
    assert normalizer.normalize("ACME CLOUD and acme").text == "AcmeCloud and ACME"


def test_normalizer_rejects_non_string():
    with pytest.raises(TypeError):
        bs.GlossaryNormalizer().normalize(None)  # type: ignore[arg-type]


def test_english_spoken_digits():
    result = bs.GlossaryNormalizer().normalize("one two three four")
    assert result.text == "1234"
    assert result.normalized_digit_groups == ("1234",)


def test_english_hyphenated_digits():
    assert bs.GlossaryNormalizer().normalize("zero-one-two").text == "012"


def test_chinese_spoken_digits():
    result = bs.GlossaryNormalizer().normalize("电话一三八零零一二三四")
    assert result.text == "电话138001234"


def test_chinese_spoken_digits_with_spaces():
    assert bs.GlossaryNormalizer().normalize("订单 零 一 二 三").text == "订单 0123"


def test_numeric_spacing_is_compacted():
    assert bs.GlossaryNormalizer().normalize("code 0 1 2 3").text == "code 0123"


def test_ambiguous_oh_is_flagged():
    result = bs.GlossaryNormalizer().normalize("oh two five")
    assert result.needs_confirmation
    assert result.ambiguities[0].token.lower() == "oh"
    assert "confirm" in result.ambiguities[0].read_back.lower()


def test_ambiguous_chinese_liang_is_flagged():
    result = bs.GlossaryNormalizer().normalize("两三四")
    assert result.needs_confirmation
    assert result.text == "234"


def test_unrelated_single_number_word_is_preserved():
    assert bs.GlossaryNormalizer().normalize("one reason").text == "one reason"


def test_normalization_result_serializes():
    value = bs.GlossaryNormalizer().normalize("open eye oh two")
    payload = value.to_dict()
    assert payload["text"] == "OpenAI 02"
    assert payload["needs_confirmation"] is True
    json.dumps(payload, ensure_ascii=False)


# Translator and pipeline ---------------------------------------------------

def test_language_normalization_aliases():
    assert bs.normalize_language("zh-CN") == "zh"
    assert bs.normalize_language("EN_us") == "en"
    assert bs.normalize_language("japanese") == "ja"


def test_detect_language():
    assert bs.detect_language("你好") == "zh"
    assert bs.detect_language("こんにちは") == "ja"
    assert bs.detect_language("hello") == "en"


@pytest.mark.parametrize(
    "source,target,text,expected",
    [
        ("zh", "en", "你好", "Hello"),
        ("en", "zh", "thank you", "谢谢"),
        ("zh", "ja", "谢谢", "ありがとう"),
        ("ja", "zh", "こんにちは", "你好"),
        ("en", "ja", "please wait", "少々お待ちください"),
        ("ja", "en", "ありがとう", "Thank you"),
    ],
)
def test_offline_phrase_translation(source, target, text, expected):
    assert bs.OfflineRuleTranslator().translate(text, source, target) == expected


def test_offline_unknown_translation_is_deterministic():
    translator = bs.OfflineRuleTranslator()
    assert translator.translate("Acme 123", "en", "zh") == "Acme 123"
    assert translator.translate("hello", "en", "en") == "hello"


def test_pipeline_partial_cue_has_synced_times():
    pipeline = bs.BilingualSubtitlePipeline(target_language="en")
    cue = pipeline.process(chunk(text="你好", start_ms=100, end_ms=500))
    assert cue.cue_id == "s1"
    assert cue.start_ms == 100
    assert cue.end_ms == 500
    assert cue.translated_text == "Hello"
    assert cue.is_final is False


def test_pipeline_partial_update_replaces_cue():
    pipeline = bs.BilingualSubtitlePipeline(target_language="en")
    pipeline.process(chunk(text="你"))
    cue = pipeline.process(chunk(text="你好", is_final=True))
    assert cue.translated_text == "Hello"
    assert pipeline.get("s1").is_final
    assert len(pipeline.cues) == 1


def test_pipeline_dedup_returns_none():
    pipeline = bs.BilingualSubtitlePipeline()
    assert pipeline.process(chunk()) is not None
    assert pipeline.process(chunk()) is None


def test_pipeline_uses_chunk_language():
    pipeline = bs.BilingualSubtitlePipeline(target_language="ja")
    cue = pipeline.process(chunk(text="你好", language="zh"))
    assert cue.source_language == "zh"
    assert cue.target_language == "ja"
    assert cue.translated_text == "こんにちは"


def test_pipeline_custom_translator_protocol():
    class Echo:
        def translate(self, text, source_language, target_language):
            return f"{target_language}:{text}"

    cue = bs.BilingualSubtitlePipeline(translator=Echo()).process(chunk(text="hello", language="en"), target_language="ja")
    assert cue.translated_text == "ja:hello"


def test_pipeline_glossary_and_confirmation_flow():
    cue = bs.BilingualSubtitlePipeline().process(chunk(text="open eye oh two", is_final=True, language="en"))
    assert cue.source_text == "OpenAI 02"
    assert cue.needs_confirmation
    assert cue.replacements[0].canonical == "OpenAI"


def test_pipeline_process_many_targets():
    pipeline = bs.BilingualSubtitlePipeline(source_language="zh")
    cues = pipeline.process_many(chunk(text="你好"), ["en", "ja"])
    assert [cue.translated_text for cue in cues] == ["Hello", "こんにちは"]
    assert [cue.target_language for cue in cues] == ["en", "ja"]


def test_cue_properties_and_dict():
    cue = bs.BilingualSubtitlePipeline().process(chunk())
    assert cue.id == "s1"
    assert cue.text == "你好"
    assert cue.translation == "Hello"
    assert cue.duration_ms == 900
    assert cue.bilingual_text == "你好\nHello"
    assert cue.to_dict()["translation"] == "Hello"
    assert cue.to_dict()["needs_readback"] is False


# Exporters -----------------------------------------------------------------

def make_cues():
    pipeline = bs.BilingualSubtitlePipeline()
    return [
        pipeline.process(chunk(text="你好", is_final=True)),
        pipeline.process(chunk(id="s2", speaker="assistant", start_ms=1000, end_ms=2000, text="谢谢", is_final=True)),
    ]


def test_webvtt_header_timestamps_and_speaker():
    value = bs.export_webvtt(make_cues())
    assert value.startswith("WEBVTT\n")
    assert "00:00:00.000 --> 00:00:00.900" in value
    assert "caller: 你好\nHello" in value


def test_webvtt_can_omit_speaker():
    value = bs.export_webvtt(make_cues(), include_speaker=False)
    assert "caller:" not in value


def test_srt_uses_comma_milliseconds():
    value = bs.export_srt(make_cues())
    assert value.startswith("1\n00:00:00,000 --> 00:00:00,900\n")
    assert "2\n00:00:01,000 --> 00:00:02,000" in value


def test_jsonl_is_parseable_and_unicode_safe():
    value = bs.export_swiftui_jsonl(make_cues())
    rows = [json.loads(line) for line in value.splitlines()]
    assert len(rows) == 2
    assert rows[0]["source_text"] == "你好"
    assert "\\u4f60" not in value


def test_export_dispatch_and_bad_format():
    cues = make_cues()
    assert bs.export_cues(cues, "vtt").startswith("WEBVTT")
    assert bs.export_cues(cues, ".srt").startswith("1\n")
    assert json.loads(bs.export_cues(cues, "jsonl").splitlines()[0])["id"] == "s1"
    with pytest.raises(ValueError):
        bs.export_cues(cues, "txt")


def test_timestamp_rounding_and_hour():
    assert bs._timestamp(3_661_234) == "01:01:01.234"
    assert bs._timestamp(3_661_234, webvtt=False) == "01:01:01,234"


# CLI -----------------------------------------------------------------------
def run_cli(*args, input_text=""):
    return subprocess.run([sys.executable, str(MODULE), *args], input=input_text, text=True, capture_output=True)


def test_cli_glossary_json():
    result = run_cli("glossary", "open eye oh two")
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["text"] == "OpenAI 02"


def test_cli_glossary_text_option():
    result = run_cli("glossary", "--text", "chat gpt")
    assert result.returncode == 0
    assert json.loads(result.stdout)["text"] == "ChatGPT"


def test_cli_glossary_lists_default_terms():
    result = run_cli("glossary", "--list-glossary")
    assert result.returncode == 0
    glossary = json.loads(result.stdout)["glossary"]
    assert glossary["call pilot"] == "CallPilot"
    assert glossary["gemini live"] == "Gemini Live"
    assert glossary["h f p"] == "HFP"
    assert glossary["air pods"] == "AirPods"
    assert glossary["s f express"] == "SF Express"


def test_cli_glossary_list_uses_custom_file(tmp_path):
    glossary_file = tmp_path / "glossary.json"
    glossary_file.write_text(json.dumps({"my service": "MyService"}), encoding="utf-8")
    result = run_cli("glossary", "--list-glossary", "--glossary", str(glossary_file))
    assert result.returncode == 0
    assert json.loads(result.stdout)["glossary"]["my service"] == "MyService"


def test_cli_stream_jsonl():
    result = run_cli("stream", "--target", "en", input_text=json.dumps(chunk(is_final=True), ensure_ascii=False) + "\n")
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["translated_text"] == "Hello"
    assert {
        "speaker", "source_text", "translated_text", "is_final", "needs_readback",
    }.issubset(payload)


def test_stream_jsonl_decodes_with_swift_jsondecoder(tmp_path):
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        pytest.skip("swiftc is unavailable")
    swift_source = textwrap.dedent(
        """
        import Foundation

        struct LiveCue: Decodable {
            let cue_id: String
            let speaker: String
            let source_text: String
            let translated_text: String
            let is_final: Bool
            let needs_readback: Bool
        }

        let input = FileHandle.standardInput.readDataToEndOfFile()
        let lines = String(data: input, encoding: .utf8)!.split(separator: "\\n")
        let decoder = JSONDecoder()
        var cues: [LiveCue] = []
        for line in lines {
            cues.append(try decoder.decode(LiveCue.self, from: Data(line.utf8)))
        }
        print("decoded=\\(cues.count);readback=\\(cues[0].needs_readback)")
        """
    )
    source_file = tmp_path / "DecodeLiveCue.swift"
    binary_file = tmp_path / "decode-live-cue"
    source_file.write_text(swift_source, encoding="utf-8")
    compile_result = subprocess.run(
        [
            swiftc,
            str(source_file),
            "-module-cache-path",
            str(tmp_path / "swift-module-cache"),
            "-o",
            str(binary_file),
        ],
        text=True,
        capture_output=True,
    )
    assert compile_result.returncode == 0, compile_result.stderr
    stream_input = json.dumps(
        chunk(text="你好 oh two", is_final=True), ensure_ascii=False
    ) + "\n"
    stream_result = run_cli("stream", input_text=stream_input)
    assert stream_result.returncode == 0, stream_result.stderr
    decode_result = subprocess.run(
        [str(binary_file)], input=stream_result.stdout, text=True, capture_output=True
    )
    assert decode_result.returncode == 0, decode_result.stderr
    assert decode_result.stdout.strip() == "decoded=1;readback=true"


def test_cli_stream_deduplicates():
    line = json.dumps(chunk(is_final=True), ensure_ascii=False)
    result = run_cli("stream", input_text=line + "\n" + line + "\n")
    assert result.returncode == 0
    assert len(result.stdout.splitlines()) == 1


def test_cli_export_json_response():
    cue = make_cues()[0].to_dict()
    result = run_cli("export", "--format", "vtt", input_text=json.dumps(cue) + "\n")
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["format"] == "vtt"
    assert payload["content"].startswith("WEBVTT")


def test_cli_export_output_file(tmp_path):
    cue = make_cues()[0].to_dict()
    output = tmp_path / "sub.srt"
    result = run_cli("export", "--format", "srt", "--output", str(output), input_text=json.dumps(cue) + "\n")
    assert result.returncode == 0
    assert output.read_text().startswith("1\n")
    assert json.loads(result.stdout)["count"] == 1


def test_cli_rejects_malformed_json():
    result = run_cli("stream", input_text="not-json\n")
    assert result.returncode != 0
    assert "JSON" in result.stderr
