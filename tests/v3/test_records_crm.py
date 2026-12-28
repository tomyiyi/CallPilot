"""Offline regression tests. All libraries, recordings and exports live under tmp_path."""

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
import wave

import pytest

import records_crm as crm


START = "2026-12-28T09:00:00+08:00"
BOOKING = ("Caller: Please book tomorrow at 3 PM.\n"
           "Assistant: Confirmed. Order number A-12345. Cost $12.50.")
SCRIPT = Path(crm.__file__).resolve()


def wav(path, samples=None, *, rate=8000, channels=1, width=2):
    path.parent.mkdir(parents=True, exist_ok=True)
    if samples is None:
        samples = [80, -80] * 128
    if width == 1:
        data = bytes(v + 128 for v in samples)
    else:
        data = b"".join(v.to_bytes(width, "little", signed=True) for v in samples)
    with wave.open(str(path), "wb") as out:
        out.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        out.writeframes(data)
    return path


def put_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def call(folder, text=BOOKING, **meta):
    path = wav(folder / "call.wav")
    put_json(folder / "metadata.json", {"started_at": START, **meta})
    if text is not None:
        (folder / "transcript.txt").write_text(text, encoding="utf-8")
    return path


def read(folder):
    source, = crm.scan_recordings(folder)
    return crm.read_record(source)


@pytest.fixture
def library(tmp_path):
    with crm.RecordsCRM(tmp_path / "db" / "calls.sqlite3") as db:
        yield db


@pytest.fixture
def booked(tmp_path):
    call(tmp_path, phone="+1 (202) 555-0117", contact_name="Example", tags=["预约"])
    return read(tmp_path)


# WAV metadata and RMS -------------------------------------------------------

@pytest.mark.parametrize("width", [1, 2, 3, 4])
def test_integer_pcm_all_widths(tmp_path, width):
    low = -(1 << (8 * width - 1))
    path = wav(tmp_path / "tone.wav", [low] * 8 + [low // 2] * 8 + [0] * 16,
               width=width, rate=44100)
    info = crm.read_wav(path)
    assert info["sample_rate"] == 44100 and info["sample_width"] == width
    assert info["frame_count"] == 32
    assert info["duration_seconds"] == 32 / 44100
    assert info["waveform"] == [1.0] * 8 + [0.5] * 8 + [0.0] * 16


@pytest.mark.parametrize("count", [0, 1, 17, 32, 1003])
def test_silence_is_finite_and_zero(tmp_path, count):
    path = wav(tmp_path / "silence.wav", [0] * count, width=1)
    assert crm.read_wav(path)["waveform"] == [0.0] * 32


def test_short_clip_fills_display(tmp_path):
    info = crm.read_wav(wav(tmp_path / "short.wav", [-100, 20]))
    assert info["waveform"] == [1.0] * 16 + [0.2] * 16


@pytest.mark.parametrize("frames,rate,width,channels", [
    (1, 48000, 1, 1), (7, 16000, 2, 2), (31, 8000, 3, 1),
    (32, 8000, 4, 2), (33, 8000, 2, 1), (399, 8000, 2, 2), (2204, 44100, 3, 2),
])
def test_sub_50ms_waveforms_survive_indexing(tmp_path, library, frames, rate, width, channels):
    peak = 1 << (width * 8 - 1)
    samples = [(-peak, 0, peak - 1)[i % 3] for i in range(frames * channels)]
    root = tmp_path / "short"
    wav(root / "clip.wav", samples, rate=rate, width=width, channels=channels)
    assert library.index(root)["added"] == 1
    card, = library.search()["records"]
    assert card["duration_seconds"] == frames / rate < 0.05
    bars = card["waveform"]
    assert len(bars) == 32 and max(bars) == 1.0
    assert all(isinstance(v, float) and math.isfinite(v) and 0.0 <= v <= 1.0 for v in bars)


def test_stereo_phase_and_channel_energy(tmp_path):
    path = wav(tmp_path / "stereo.wav", [300, -300] * 16 + [300, 0] * 16, channels=2)
    info = crm.read_wav(path)
    assert info["frame_count"] == 32
    assert info["channels"] == 2 and info["duration_seconds"] == 32 / 8000
    assert info["waveform"] == pytest.approx([1.0] * 16 + [math.sqrt(0.5)] * 16)


def test_rms_is_neither_peak_nor_average(tmp_path):
    audio = [20, 0, 0, 0] + [20, -20, 20, -20] + [0] * 120
    result = crm.read_wav(wav(tmp_path / "rms.wav", audio))
    assert result["waveform"] == [0.5, 1.0] + [0.0] * 30


def test_odd_frame_count_consumes_tail(tmp_path):
    samples = [i * 7 - 234 for i in range(105)]
    result = crm.read_wav(wav(tmp_path / "odd.wav", samples, rate=11025))
    expected = []
    for i in range(32):
        group = samples[i * 105 // 32:(i + 1) * 105 // 32]
        expected.append(math.sqrt(sum(v ** 2 for v in group) / len(group)))
    assert result["waveform"] == pytest.approx([v / max(expected) for v in expected])


def test_large_bins_read_in_chunks(tmp_path, monkeypatch):
    path = tmp_path / "long.wav"
    count = 32769
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", ""))
        out.writeframes(struct.pack("<h", -2000) * (32 * count))
    original = wave.Wave_read.readframes

    def bounded(self, n):
        assert n <= 32768
        return original(self, n)

    monkeypatch.setattr(wave.Wave_read, "readframes", bounded)
    assert crm.read_wav(path)["waveform"] == [1.0] * 32


@pytest.mark.parametrize("damage", ["junk", "empty", "truncated", "format", "rate", "partial"])
def test_corrupt_audio_isolated_from_healthy_calls(tmp_path, library, damage):
    good = call(tmp_path / "z-good")
    bad = wav(tmp_path / "a-bad" / "bad.wav")
    raw = bytearray(bad.read_bytes())
    if damage == "format":
        struct.pack_into("<H", raw, 20, 7)
    elif damage == "rate":
        struct.pack_into("<I", raw, 24, 0)
    elif damage == "partial":
        struct.pack_into("<I", raw, 40, len(raw) - 45)
    elif damage == "truncated":
        del raw[-7:]
    elif damage == "empty":
        raw.clear()
    else:
        raw = b"not a recording"
    bad.write_bytes(raw)
    stats = library.index(tmp_path)
    assert stats["discovered"] == 2 and stats["added"] == 1
    error, = stats["errors"]
    assert Path(error["path"]) == bad.resolve() and error["error"]
    assert library.search()["records"][0]["wav_path"] == str(good.resolve())


# Discovery and enrichment --------------------------------------------------

def test_bare_wav_uses_mtime_and_empty_fields(tmp_path):
    path = wav(tmp_path / "Audio.WAV")
    os.utime(path, (1780000000, 1780000000))
    record = read(tmp_path)
    assert datetime.fromisoformat(record["started_at"]).timestamp() == 1780000000
    assert record["phone"] == record["transcript"] == ""
    assert record["amounts"] == record["reference_ids"] == record["tags"] == []
    assert record["outcome"] == "unresolved" and record["appointment_at"] is None
    assert record["summary"] and record["outcome_badge"]


def test_discovery_recurses_excludes_unrelated_and_symlinks(tmp_path):
    first = wav(tmp_path / "one.WAV")
    second = wav(tmp_path / "下一级" / "sub" / "two.wav")
    (tmp_path / "copy.wav").symlink_to(first)
    (tmp_path / "link").symlink_to(second.parent, target_is_directory=True)
    (tmp_path / "not-wav.mp3").touch()
    extra = tmp_path / "no-recording"
    extra.mkdir()
    (extra / "transcript.txt").touch()
    assert [item.wav for item in crm.scan_recordings(tmp_path)] == [first.resolve(), second.resolve()]


def test_index_skips_external_duplicate_and_dangling_wav_symlinks(tmp_path, library):
    root = tmp_path / "recordings"
    real = wav(root / "real.wav")
    outside = wav(tmp_path / "outside.wav", [1] * 12)
    (root / "external.WAV").symlink_to(outside)
    (root / "alias.wav").symlink_to(real.name)
    (root / "broken.wav").symlink_to("missing.wav")
    scan = library.index(root)
    assert scan["discovered"] == scan["added"] == 1 and scan["errors"] == []
    card, = library.search()["records"]
    assert card["wav_path"] == str(real.resolve())
    assert library.stats()["total_recordings"] == 1

    real.unlink()
    real.symlink_to(outside)
    assert library.index(root)["removed"] == 1
    assert library.stats()["total_recordings"] == 0


def test_shared_folder_prefers_matching_stem(tmp_path):
    wav(tmp_path / "first.wav")
    wav(tmp_path / "second.wav")
    (tmp_path / "transcript.txt").write_text("shared", encoding="utf-8")
    (tmp_path / "first.TXT").write_text("mine", encoding="utf-8")
    records = [crm.read_record(item) for item in crm.scan_recordings(tmp_path)]
    assert [r["transcript"] for r in records] == ["mine", "shared"]
    assert records[0]["id"] != records[1]["id"]


def test_single_arbitrary_text_and_metadata_aliases(tmp_path):
    wav(tmp_path / "a.wav")
    (tmp_path / "notes.txt").write_text("\ufeffhello", encoding="utf-8")
    put_json(tmp_path / "METADATA.JSON", {
        "id": "example-1", "name": "Demo", "phone_number": "555-0101",
        "tags": ["new", "new", " ", None], "summary": "一行\n  摘要",
    })
    record = read(tmp_path)
    assert record["transcript"] == "hello" and record["call_id"] == "example-1"
    assert record["phone"] == "555-0101" and record["contact_name"] == "Demo"
    assert record["summary"] == "一行 摘要" and record["tags"] == ["new"]


def test_jsonl_priority_skips_bad_turns_and_anchors_relative_time(tmp_path):
    wav(tmp_path / "voice.wav")
    (tmp_path / "transcript.txt").write_text("stale", encoding="utf-8")
    turns = [
        '{"role":"caller","timestamp":1.23,"content":"你好"}',
        "bad JSON", "[]", '{"speaker":"assistant"}', "",
        json.dumps({"speaker": "caller", "text": "Please book tomorrow at 3 PM.", "timestamp": START}),
        '{"role":"assistant","text":"Confirmed."}',
    ]
    (tmp_path / "transcript.jsonl").write_text("\n".join(turns), encoding="utf-8")
    record = read(tmp_path)
    assert record["started_at"] == START
    assert record["appointment_at"] == "2026-12-29T15:00:00+08:00"
    assert record["transcript"].splitlines() == [
        "caller: 你好", "caller: Please book tomorrow at 3 PM.", "assistant: Confirmed.",
    ]
    assert len(record["warnings"]) == 1 and "3 invalid" in record["warnings"][0]


@pytest.mark.parametrize("stamp", [1780000000, 1780000000000])
def test_unix_metadata_in_seconds_or_milliseconds(tmp_path, stamp):
    call(tmp_path, started_at=stamp, timezone="UTC")
    record = read(tmp_path)
    assert datetime.fromisoformat(record["started_at"]).timestamp() == 1780000000
    assert record["started_at"].endswith("+00:00")


@pytest.mark.parametrize("bad_meta", [b"{", b"null", b"[]", b"\xff"])
def test_malformed_metadata_preserves_audio_and_transcript(tmp_path, bad_meta):
    call(tmp_path)
    (tmp_path / "metadata.json").write_bytes(bad_meta)
    record = read(tmp_path)
    assert record["warnings"] and record["frame_count"] == 256
    assert record["transcript"] == BOOKING


def test_enrichment_attaches_complete_card(booked):
    assert booked["outcome"] == "confirmed" and booked["outcome_badge"] == "已确认"
    assert booked["appointment_at"] == "2026-12-29T15:00:00+08:00"
    assert booked["reference_ids"] == ["A-12345"]
    assert booked["amounts"] == [{"currency": "USD", "amount": "12.50"}]
    assert "book" in booked["summary"] and "\n" not in booked["summary"]


def test_chinese_booking_and_amount(tmp_path):
    call(tmp_path, "客户：明天下午3点预约体检。\n助手：已确认。工单号ABC-4321。费用300元。")
    record = read(tmp_path)
    assert record["appointment_at"] == "2026-12-29T15:00:00+08:00"
    assert record["reference_ids"] == ["ABC-4321"]
    assert record["amounts"] == [{"currency": "CNY", "amount": "300.00"}]


def test_generic_reference_ids_supplement_analyzer_output(tmp_path, library):
    call(tmp_path, "Reference ID: CR-4199. 参考号：YB-005. Ref #CR-4199.")
    library.index(tmp_path)
    card, = library.search("cr4199")["records"]
    assert card["reference_ids"] == ["CR-4199", "YB-005"]


def test_long_call_summary_prefers_booking(tmp_path):
    call(tmp_path, "Hi\n" * 20 + "Appointment " + "a" * 512)
    summary = read(tmp_path)["summary"]
    assert summary.endswith("…") and len(summary) == 160
    assert "Appointment" in summary and "\n" not in summary


def test_optional_analyzer_receives_recorded_clock(tmp_path, monkeypatch):
    def fake(text, **options):
        assert text == "example"
        assert options["now"].isoformat() == START
        assert options["timezone"] == "Asia/Shanghai"
        assert options["call_id"] and options["format"] == "text"
        return {"outcome": "rescheduled", "appointment": None,
                "references": [{"id": "TK-002"}], "amounts": []}

    monkeypatch.setattr(crm, "analyze", fake)
    call(tmp_path, "example")
    record = read(tmp_path)
    assert not record["warnings"]
    assert record["outcome"] == "rescheduled" and record["reference_ids"] == ["TK-002"]


def test_analyzer_exception_switches_to_fallback(tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(crm, "analyze", unavailable)
    call(tmp_path)
    record = read(tmp_path)
    assert "fallback" in record["warnings"][0]
    assert record["appointment_at"] == "2026-12-29T15:00:00+08:00"
    assert record["amounts"][0]["amount"] == "12.50"


@pytest.mark.parametrize("text,outcome,slot", [
    (BOOKING, "confirmed", "2026-12-29T15:00:00+08:00"),
    ("预约明天下午3点，已确认，订单号A-123。", "confirmed", "2026-12-29T15:00:00+08:00"),
    ("Rescheduled appointment 2027-01-02T14:00:00Z", "rescheduled", "2027-01-02T22:00:00+08:00"),
    ("Call me back", "callback_needed", None),
    ("Appointment 2026-12-31 cancelled", "declined", None),
    ("Appointment 2027-02-30", "unresolved", None),
    ("Your card expires 2027-01-02", "unresolved", None),
])
def test_missing_analyzer_deterministic_fallback(tmp_path, monkeypatch, text, outcome, slot):
    monkeypatch.setattr(crm, "analyze", None)
    call(tmp_path, text)
    one = read(tmp_path)
    assert one == read(tmp_path)
    assert one["outcome"] == outcome and one["appointment_at"] == slot


def test_fallback_extracts_deduplicated_references_and_currencies(tmp_path, monkeypatch):
    monkeypatch.setattr(crm, "analyze", None)
    call(tmp_path, "Ticket #A-900, 工单号A-900. USD 1,250.50, $1250.50, 55元")
    record = read(tmp_path)
    assert record["reference_ids"] == ["A-900"]
    assert record["amounts"] == [
        {"currency": "USD", "amount": "1250.50"}, {"currency": "CNY", "amount": "55.00"},
    ]


# FTS5 and filters -----------------------------------------------------------

@pytest.fixture
def indexed(tmp_path, library):
    root = tmp_path / "recordings"
    call(root / "one", BOOKING + "\n客户：请查一下物流状态，谢谢。", call_id="one",
         phone="+1 (202) 555-0117", contact_name="Zoë", tags=["VIP", "vip", "物流"],
         summary="Premium 回访", reference_ids=["REF-9042"])
    call(root / "two", "Call me back about the refund.", call_id="two",
         phone="555-0123", tags=["VIPs"], started_at="2026-12-29T00:00:00+08:00")
    call(root / "three", "物流已经签收。", call_id="three",
         tags=["物流"], started_at="2026-12-27T23:59:59+08:00")
    assert library.index(root)["added"] == 3
    return library


def ids(result):
    return [card["call_id"] for card in result["records"]]


def test_index_uses_fts5_table_and_persists(tmp_path, indexed):
    sql = indexed.db.execute("SELECT sql FROM sqlite_master WHERE name='recording_fts'").fetchone()[0]
    assert "using fts5" in sql.lower()
    with crm.RecordsCRM(tmp_path / "db" / "calls.sqlite3") as reopened:
        assert ids(reopened.search("Premium")) == ["one"]


@pytest.mark.parametrize("term,expected", [
    ("物", ["one", "three"]),
    ("物流", ["one", "three"]),
    ("流状态", ["one"]),
    ("物状", []),
    ("回访", ["one"]),
    ("PREMIUM", ["one"]),
    ("ｐｒｅｍ", ["one"]),
    ("Zoë", ["one"]),
    ("reFUN", ["two"]),
    ("2025550117", ["one"]),
    ("+1 (202) 555-0117", ["one"]),
    ("0117", ["one"]),
    ("555-0123", ["two"]),
    ("REF-9042", ["one"]),
    ("ref9042", ["one"]),
    ("A-12345", ["one"]),
    ("物流 PREMIUM", ["one"]),
    ("物流 refund", []),
    ('" OR * (refund)', []),
])
def test_keyword_search_across_fields(indexed, term, expected):
    result = indexed.search(term)
    assert ids(result) == expected and result["total"] == len(expected)


def test_tag_is_exact_casefolded_and_does_not_multiply_rows(indexed):
    assert ids(indexed.search(tag="ViP")) == ["one"]
    assert ids(indexed.search(tag="物流")) == ["one", "three"]
    assert ids(indexed.search(tag="VI")) == []


def test_combined_filters_and_date_boundaries(indexed):
    result = indexed.search("物流", tag="物流", outcome="confirmed",
                            date_from="2026-12-28", date_to="2026-12-28")
    assert ids(result) == ["one"]
    assert ids(indexed.search(date_to="2026-12-27")) == ["three"]
    assert ids(indexed.search(date_from="2026-12-29")) == ["two"]
    assert ids(indexed.search(outcome="callback_needed")) == ["two"]


def test_paged_list_and_detail_shapes(indexed):
    page = indexed.search(offset=1, limit=1)
    assert ids(page) == ["one"] and page["total"] == 3
    assert "transcript" not in page["records"][0]
    assert "客户" in indexed.detail(page["records"][0]["id"])["transcript"]
    assert ids(indexed.search()) == ["two", "one", "three"]
    past = indexed.search(offset=5)
    assert past["total"] == 3 and not past["records"]


@pytest.mark.parametrize("opts", [
    {"query": "  "}, {"query": "* +()"}, {"limit": 0}, {"limit": 501},
    {"offset": -1}, {"date_from": "2026-02-30"}, {"outcome": "whatever"},
    {"date_from": "2026-12-10", "date_to": "2026-12-09"},
])
def test_bad_search_options_are_rejected(library, opts):
    with pytest.raises(ValueError):
        library.search(**opts)


# Incremental indexing, replacement and rollback -----------------------------

def test_unchanged_skips_all_decoding_and_enrichment(tmp_path, library, monkeypatch):
    call(tmp_path)
    assert library.index(tmp_path)["added"] == 1

    def unexpected(*args):
        pytest.fail("unchanged file was parsed")

    monkeypatch.setattr(crm, "read_record", unexpected)
    assert library.index(tmp_path) == {
        "added": 0, "updated": 0, "removed": 0, "skipped": 1, "discovered": 1, "errors": [],
    }


def test_edit_transcript_replaces_tokens_and_enrichment(tmp_path, library, monkeypatch):
    call(tmp_path)
    library.index(tmp_path)
    before, = library.search("book")["records"]
    monkeypatch.setattr(crm, "read_wav", lambda _: pytest.fail("re-read unchanged audio"))
    (tmp_path / "transcript.txt").write_text("Please call me back about delivery.", encoding="utf-8")
    stats = library.index(tmp_path)
    assert stats["updated"] == 1 and stats["added"] == 0 and stats["removed"] == 0
    after, = library.search("delivery")["records"]
    assert after["id"] == before["id"] and after["outcome"] == "callback_needed"
    assert after["waveform"] == before["waveform"]
    assert not after["reference_ids"] and after["appointment_at"] is None
    assert library.search("book")["total"] == library.search("A-12345")["total"] == 0


def test_metadata_only_change_refreshes_tags_and_phone(tmp_path, library):
    call(tmp_path, tags=["old"], phone="555-0155")
    library.index(tmp_path)
    put_json(tmp_path / "metadata.json", {"tags": ["new"], "phone": "555-0111", "summary": "resupply"})
    assert library.index(tmp_path)["updated"] == 1
    assert not library.search(tag="old")["total"] and not library.search("0155")["total"]
    assert library.search("resupply 0111", tag="new")["total"] == 1


def test_added_and_removed_sidecars(tmp_path, library):
    wav(tmp_path / "call.wav")
    library.index(tmp_path)
    path = tmp_path / "transcript.txt"
    path.write_text("Grapefruit", encoding="utf-8")
    assert library.index(tmp_path)["updated"] == 1
    assert library.search("Grapefruit")["total"] == 1
    path.unlink()
    assert library.index(tmp_path)["updated"] == 1
    assert library.search("Grapefruit")["total"] == 0


def test_wav_replacement_changes_frames_and_bars(tmp_path, library):
    path = call(tmp_path)
    library.index(tmp_path)
    wav(path, [0] * 1001, rate=16000)
    assert library.index(tmp_path)["updated"] == 1
    card, = library.search()["records"]
    assert card["waveform"] == [0.0] * 32 and card["duration_seconds"] == 1001 / 16000


def test_deletion_is_root_scoped_and_removes_related_data(tmp_path, library):
    a, b = tmp_path / "a", tmp_path / "b"
    path = call(a, "pineapple", tags=["yellow"])
    call(b, "watermelon", tags=["green"])
    library.index(a)
    library.index(b)
    path.unlink()
    assert library.index(a)["removed"] == 1
    assert library.search("pineapple")["total"] == 0
    assert library.search("watermelon", tag="green")["total"] == 1
    assert library.db.execute("SELECT count(*) FROM recording_fts").fetchone()[0] == 1
    assert library.db.execute("SELECT tag FROM recording_tags").fetchall() == [("green",)]


def test_changed_invalid_wav_and_repair(tmp_path, library):
    path = call(tmp_path)
    library.index(tmp_path)
    path.write_bytes(b"RIFF")
    bad = library.index(tmp_path)
    assert bad["removed"] == 1 and bad["errors"]
    assert library.search()["total"] == 0
    wav(path)
    assert library.index(tmp_path)["added"] == 1
    assert library.search("A-12345")["total"] == 1


def test_missing_root_never_prunes(tmp_path, library):
    root = tmp_path / "audio"
    call(root)
    library.index(root)
    root.rename(tmp_path / "elsewhere")
    with pytest.raises(FileNotFoundError):
        library.index(root)
    assert library.search()["total"] == 1


def test_interrupted_scan_rolls_back_card_fts_and_tags(tmp_path, library, monkeypatch):
    call(tmp_path, "before", tags=["old"])
    library.index(tmp_path)
    before = library.stats()
    call(tmp_path, "after", tags=["new"])
    original = crm.scan_recordings

    def interrupted(root):
        yield from original(root)
        raise PermissionError("unreadable subdirectory")

    monkeypatch.setattr(crm, "scan_recordings", interrupted)
    with pytest.raises(PermissionError):
        library.index(tmp_path)
    assert library.search("before", tag="old")["total"] == 1
    assert library.search("after", tag="new")["total"] == 0
    assert library.stats() == before


def test_file_changed_mid_read_retries_next_scan(tmp_path, library, monkeypatch):
    call(tmp_path, "before")
    library.index(tmp_path)
    transcript = tmp_path / "transcript.txt"
    transcript.write_text("changing", encoding="utf-8")
    original = crm.read_record

    def racing(*args, **kwargs):
        result = original(*args, **kwargs)
        transcript.write_text("finished", encoding="utf-8")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(crm, "read_record", racing)
        result = library.index(tmp_path)
    assert result["errors"] and not result["removed"]
    assert library.search("before")["total"] == 1
    assert library.index(tmp_path)["updated"] == 1
    assert library.search("finished")["total"] == 1


def test_other_connection_can_search_during_index(tmp_path, library, monkeypatch):
    path = tmp_path / "audio"
    call(path, "before")
    library.index(path)
    call(path, "after")
    original = crm.scan_recordings

    def scan_and_read(root):
        yield from original(root)
        with crm.RecordsCRM(tmp_path / "db" / "calls.sqlite3") as reader:
            assert reader.search("before")["total"] == 1
            assert reader.search("after")["total"] == 0

    monkeypatch.setattr(crm, "scan_recordings", scan_and_read)
    library.index(path)
    assert library.search("after")["total"] == 1


def test_force_rebuild_keeps_single_entry(tmp_path, library):
    call(tmp_path)
    library.index(tmp_path)
    assert library.index(tmp_path, force=True)["updated"] == 1
    assert library.search("book")["total"] == 1
    assert library.db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


# Library summary ------------------------------------------------------------

def test_stats_track_updates_skips_and_removal_across_roots(tmp_path, library, monkeypatch):
    class Clock(datetime):
        stamp = "2030-01-01T00:00:00+00:00"

        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(cls.stamp).astimezone(tz)

    monkeypatch.setattr(crm, "datetime", Clock)
    first, second = tmp_path / "first", tmp_path / "second"
    call(first)
    library.index(first)
    initial = library.stats()
    assert datetime.fromisoformat(initial["latest_indexed_at"]) == Clock.now(timezone.utc)

    Clock.stamp = "2030-02-01T00:00:00+00:00"
    assert library.index(first)["skipped"] == 1
    assert library.stats() == initial
    path = call(second, started_at="2025-01-01T00:00:00Z")
    library.index(second)
    both = library.stats()
    assert both["outcome_counts"] == {"confirmed": 2}
    assert datetime.fromisoformat(both["latest_indexed_at"]) == Clock.now(timezone.utc)

    Clock.stamp = "2030-03-01T00:00:00+00:00"
    wav(path, [1] * 111, rate=44100)
    (second / "transcript.txt").write_text("Call me back.", encoding="utf-8")
    assert library.index(second)["updated"] == 1
    changed = library.stats()
    assert changed["total_recordings"] == 2
    assert changed["total_duration_seconds"] == pytest.approx(256 / 8000 + 111 / 44100)
    assert changed["outcome_counts"] == {"confirmed": 1, "callback_needed": 1}
    assert datetime.fromisoformat(changed["latest_indexed_at"]) == Clock.now(timezone.utc)

    path.unlink()
    assert library.index(second)["removed"] == 1
    assert library.stats() == initial


def test_legacy_database_recovers_duration_without_audio(tmp_path):
    root = tmp_path / "audio"
    audio = call(root)
    card = read(root)
    text = card.pop("transcript")
    audio.unlink()
    path = tmp_path / "legacy.sqlite3"
    legacy = sqlite3.connect(path)
    try:
        legacy.executescript("""
            CREATE TABLE recordings(
                rowid INTEGER PRIMARY KEY, id TEXT UNIQUE, root TEXT, signature TEXT,
                started REAL, day TEXT, outcome TEXT, card TEXT, transcript TEXT
            );
            CREATE INDEX by_outcome ON recordings(outcome);
        """)
        legacy.execute("INSERT INTO recordings VALUES (1,?,?,?,?,?,?,?,?)",
                       (card["id"], str(root.resolve()), "old", datetime.fromisoformat(START).timestamp(),
                        START[:10], card["outcome"], json.dumps(card), text))
        legacy.commit()
    finally:
        legacy.close()
    with crm.RecordsCRM(path) as db:
        assert db.stats() == {
            "total_recordings": 1, "total_duration_seconds": 256 / 8000,
            "outcome_counts": {"confirmed": 1}, "latest_indexed_at": None,
        }
        assert db.detail(card["id"]) == {**card, "transcript": text}
    with crm.RecordsCRM(path) as db:
        call(root)
        assert db.index(root, force=True)["updated"] == 1
        assert db.stats()["latest_indexed_at"] is not None
        assert db.search("book")["total"] == 1


# Recap, calendar and webhook bodies ----------------------------------------

def test_recap_has_structured_details_without_path_or_full_transcript(booked):
    md = crm.render_markdown(booked)
    for expected in ("# Call recap", "A-12345", "USD 12.50", "已确认", "2026-12-29T15:00:00+08:00", "预约"):
        assert expected in md
    assert booked["wav_path"] not in md and "Assistant:" not in md


def test_calendar_utc_crlf_and_stable_identity(booked):
    ics = crm.generate_ics(booked)
    assert ics == crm.generate_ics(booked)
    assert ics.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n")
    assert ics.endswith("END:VEVENT\r\nEND:VCALENDAR\r\n")
    assert "\n" not in ics.replace("\r\n", "")
    assert "DTSTAMP:20261228T010000Z\r\n" in ics
    assert "DTSTART:20261229T070000Z\r\nDTEND:20261229T073000Z" in ics
    assert "UID:" + booked["id"] + "@callpilot.local" in ics
    assert "DTEND:20261229T080000Z" in crm.generate_ics(booked, duration=60)


def test_calendar_folds_utf8_and_escapes_injected_lines(booked):
    booked["summary"] = "预约" * 60 + ",;\\\r\nATTENDEE:example"
    output = crm.generate_ics(booked)
    assert "\r\n " in output
    assert all(len(line.encode("utf-8")) <= 75 for line in output.split("\r\n"))
    assert "\r\nATTENDEE:" not in output
    unfolded = output.replace("\r\n ", "")
    assert "SUMMARY:" + "预约" * 60 + r"\,\;\\\nATTENDEE:example" in unfolded


def test_all_day_event_exclusive_next_date(booked):
    booked["appointment_at"] = "2026-12-31"
    result = crm.generate_ics(booked)
    assert "DTSTART;VALUE=DATE:20261231\r\nDTEND;VALUE=DATE:20270101" in result


@pytest.mark.parametrize("outcome,slot", [("declined", "2026-12-31"), ("unresolved", None)])
def test_no_invented_calendar_events(booked, outcome, slot):
    booked.update(outcome=outcome, appointment_at=slot)
    with pytest.raises(ValueError, match="no resolved appointment"):
        crm.generate_ics(booked)


@pytest.mark.parametrize("platform,limit", [("feishu", 4000), ("wecom", 4096)])
def test_webhook_schemas_and_utf8_limits(booked, platform, limit):
    booked["tags"] = ["中文" * 2000]
    payload = crm.webhook_payload(booked, platform)
    if platform == "feishu":
        assert payload["msg_type"] == "interactive"
        element = payload["card"]["elements"][0]
        assert element["tag"] == "div" and element["text"]["tag"] == "lark_md"
        content = element["text"]["content"]
    else:
        assert payload["msgtype"] == "markdown"
        content = payload["markdown"]["content"]
    assert "已确认" in content and content.endswith("…")
    assert len(content.encode()) <= limit and "�" not in content


# Command line and Swift bridge ---------------------------------------------

def cli(*args, code=0):
    run = subprocess.run([sys.executable, "-B", str(SCRIPT), *map(str, args)],
                         capture_output=True, encoding="utf-8", timeout=30)
    assert run.returncode == code, (run.stdout, run.stderr)
    assert run.stderr == "" and len(run.stdout.splitlines()) == 1
    result = json.loads(run.stdout)
    assert result["ok"] is (code == 0)
    return result


@pytest.fixture
def cli_db(tmp_path):
    root = tmp_path / "录音"
    call(root / "one", tags=["VIP"], phone="555-0101", call_id="demo-1")
    path = tmp_path / "crm.sqlite3"
    response = cli("--db", path, "index", root)
    assert response["command"] == "index" and response["added"] == 1
    card, = cli("list", "--db", path)["records"]
    return path, card["id"]


def test_cli_partial_success_and_skips(tmp_path):
    root = tmp_path / "源"
    call(root)
    (root / "bad.wav").write_bytes(b"broken")
    db = tmp_path / "newdb"
    result = cli("index", root, "--db", db)
    assert set(result) == {"ok", "command", "discovered", "added", "updated", "removed", "skipped", "errors"}
    assert result["discovered"] == 2 and result["added"] == 1
    assert set(result["errors"][0]) == {"path", "error"}
    assert cli("index", root, "--db", db)["skipped"] == 1
    assert cli("index", root, "--force", "--db", db)["updated"] == 1


def test_cli_list_search_and_detail_schemas(cli_db):
    db, uid = cli_db
    page = cli("list", "--db", db, "--limit", 12, "--offset", 0)
    assert page["command"] == "list" and page["total"] == 1
    assert page["limit"] == 12 and page["offset"] == 0
    hits = cli("--db", db, "search", "A-12345", "--outcome", "confirmed", "--tag", "vip",
               "--from", "2026-12-28", "--to", "2026-12-28")
    assert hits["command"] == "search" and page["records"] == hits["records"]
    card, = hits["records"]
    assert card["id"] == uid and card["call_id"] == "demo-1"
    assert "transcript" not in card and card["phone"] == "555-0101"
    assert len(card["waveform"]) == 32 and all(isinstance(x, float) for x in card["waveform"])
    assert all(isinstance(card[k], int) for k in ("channels", "sample_rate", "sample_width", "frame_count"))
    assert card["reference_ids"] == ["A-12345"] and card["warnings"] == []
    result = cli("detail", uid, "--db", db)
    assert result["command"] == "detail" and result["record"] == {**card, "transcript": BOOKING}


def test_cli_empty_library(tmp_path):
    page = cli("--db", tmp_path / "empty", "list")
    assert page == {"ok": True, "command": "list", "total": 0, "limit": 50, "offset": 0, "records": []}


def test_cli_empty_recording_directory_and_summary(tmp_path):
    root, db = tmp_path / "empty", tmp_path / "db"
    root.mkdir()
    empty = {"ok": True, "command": "stats", "total_recordings": 0,
             "total_duration_seconds": 0.0, "outcome_counts": {}, "latest_indexed_at": None}
    assert cli("stats", "--db", db) == empty
    scan = cli("index", root, "--db", db)
    assert scan == {"ok": True, "command": "index", "discovered": 0, "added": 0,
                    "updated": 0, "skipped": 0, "removed": 0, "errors": []}
    assert cli("list", "--db", db)["records"] == []
    assert cli("--db", db, "stats") == empty
    path = wav(root / "one.wav")
    cli("index", root, "--db", db)
    path.unlink()
    assert cli("index", root, "--db", db)["removed"] == 1
    assert cli("stats", "--db", db) == empty


def test_cli_stats_all_outcomes_exclude_corrupt_wavs(tmp_path, indexed):
    root = tmp_path / "recordings"
    (root / "bad.wav").write_bytes(b"corrupt")
    db = tmp_path / "db" / "calls.sqlite3"
    scan = cli("index", root, "--db", db)
    assert scan["skipped"] == 3 and len(scan["errors"]) == 1
    result = cli("stats", "--db", db)
    assert result == {"ok": True, "command": "stats", **indexed.stats()}
    assert result["total_recordings"] == 3
    assert result["total_duration_seconds"] == pytest.approx(3 * 256 / 8000)
    assert result["outcome_counts"] == {"confirmed": 1, "callback_needed": 1, "unresolved": 1}
    assert datetime.fromisoformat(result["latest_indexed_at"]).tzinfo == timezone.utc


@pytest.mark.parametrize("format", ["markdown", "ics", "feishu", "wecom"])
def test_cli_exports_file_matches_json_content(cli_db, tmp_path, format):
    db, uid = cli_db
    path = tmp_path / f"export.{format}"
    result = cli("--db", db, "export", uid, "--format", format, "--output", path)
    assert result["command"] == "export" and result["id"] == uid and result["format"] == format
    if format in ("markdown", "ics"):
        assert path.read_bytes() == result["content"].encode("utf-8")
        assert result["content"].startswith("BEGIN:VCALENDAR\r\n" if format == "ics" else "# Call recap")
    else:
        assert json.loads(path.read_bytes()) == result["content"]
        assert ("card" if format == "feishu" else "markdown") in result["content"]


def test_cli_export_does_not_overwrite(cli_db):
    db, uid = cli_db
    path = Path(cli("detail", uid, "--db", db)["record"]["wav_path"])
    original = path.read_bytes()
    result = cli("export", uid, "--db", db, "--format", "markdown", "--output", path, code=2)
    assert result["error"] and path.read_bytes() == original


def test_cli_missing_appointment_returns_json_and_no_file(tmp_path):
    root = tmp_path / "calls"
    call(root, "hello")
    path = tmp_path / "output.ics"
    db = tmp_path / "test.db"
    cli("index", root, "--db", db)
    uid = cli("list", "--db", db)["records"][0]["id"]
    result = cli("export", uid, "--format", "ics", "--db", db, "--output", path, code=2)
    assert "appointment" in result["error"] and not path.exists()


@pytest.mark.parametrize("args", [
    ["index", "nonexistent-test-recordings"], ["detail", "missing"], ["search", "((("],
    ["list", "--limit", "wrong"], ["list", "--from", "2025-99-99"], ["bad-command"],
    ["export", "id", "--format", "pdf"],
])
def test_cli_invalid_invocations_are_json(tmp_path, args):
    result = cli("--db", tmp_path / "test.db", *args, code=2)
    assert set(result) == {"ok", "command", "error"}
    assert isinstance(result["error"], str) and result["error"]


@pytest.mark.skipif(not shutil.which("swift"), reason="Swift toolchain unavailable")
def test_swift_decodes_actual_cli_responses(tmp_path):
    db, root = tmp_path / "db", tmp_path / "audio"
    call(root / "a", tags=["预约"])
    wav(root / "b" / "blank.wav", [])
    empty = cli("stats", "--db", db)
    scan = cli("index", root, "--db", db)
    stats = cli("stats", "--db", db)
    cards = cli("list", "--db", db)
    found = cli("search", "book", "--db", db)
    uid = found["records"][0]["id"]
    detail = cli("detail", uid, "--db", db)
    ics = cli("export", uid, "--format", "ics", "--db", db)
    payload = cli("export", uid, "--format", "wecom", "--db", db)
    swift = """
import Foundation
struct LibraryStats: Decodable {
    let totalRecordings: Int
    let totalDurationSeconds: Double
    let outcomeCounts: [String: Int]
    let latestIndexedAt: String?
}
struct Scan: Decodable {
    struct Failure: Decodable { let path, error: String }
    let ok: Bool
    let command: String
    let added, updated, removed, skipped, discovered: Int
    let errors: [Failure]
}
struct Card: Decodable {
    struct Amount: Decodable { let currency, amount: String }
    let id, callId, startedAt, phone, contactName, wavPath: String
    let sampleRate, sampleWidth, frameCount, channels: Int
    let durationSeconds: Double
    let waveform: [Double]
    let summary, outcome, outcomeBadge: String
    let appointmentAt, transcript: String?
    let tags, referenceIds, warnings: [String]
    let amounts: [Amount]
}
struct Page: Decodable {
    let ok: Bool
    let command: String
    let records: [Card]
    let total, offset, limit: Int
}
struct Detail: Decodable { let record: Card }
struct Export<T: Decodable>: Decodable { let id, format: String; let content: T }
struct WeCom: Decodable {
    struct Markdown: Decodable { let content: String }
    let msgtype: String
    let markdown: Markdown
}
let decoder = JSONDecoder()
decoder.keyDecodingStrategy = .convertFromSnakeCase
let input = CommandLine.arguments.dropFirst().map { Data($0.utf8) }
let scan = try decoder.decode(Scan.self, from: input[0])
let all = try decoder.decode(Page.self, from: input[1])
let hit = try decoder.decode(Page.self, from: input[2])
let detail = try decoder.decode(Detail.self, from: input[3])
let event = try decoder.decode(Export<String>.self, from: input[4])
let body = try decoder.decode(Export<WeCom>.self, from: input[5])
let empty = try decoder.decode(LibraryStats.self, from: input[6])
let stats = try decoder.decode(LibraryStats.self, from: input[7])
precondition(empty.totalRecordings == 0 && empty.outcomeCounts.isEmpty && empty.latestIndexedAt == nil)
precondition(stats.totalRecordings == 2 && stats.totalDurationSeconds == 0.032)
precondition(stats.outcomeCounts["confirmed"] == 1 && stats.latestIndexedAt != nil)
precondition(scan.added == 2 && all.records.count == 2 && hit.total == 1)
precondition(detail.record.waveform.count == 32 && detail.record.transcript != nil)
precondition(event.content.contains("BEGIN:VEVENT") && body.content.markdown.content.contains("已确认"))
print("decoded")
"""
    inputs = [json.dumps(obj, ensure_ascii=False) for obj in (scan, cards, found, detail, ics, payload, empty, stats)]
    proc = subprocess.run(["swift", "-module-cache-path", str(tmp_path / "swift-cache"), "-", *inputs],
                          input=swift, capture_output=True, encoding="utf-8", timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "decoded"
