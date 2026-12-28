# Call recordings and post-call CRM

`records_crm.py` builds a local, searchable library for a macOS voice copilot. It requires Python 3.10 or newer with SQLite FTS5. The engine uses the standard library and optionally loads the adjacent `postcall_analyzer.py`. It never sends audio, transcripts, or webhook requests.

## Quick start

Run `index` after a call finishes and whenever a transcript or metadata file changes. The CLI uses `~/Library/Application Support/CallPilot/records_crm.sqlite3` by default. Pass `--db PATH` before or after the command to choose a different library.

```sh
python3 -B records_crm.py index "$HOME/Recordings"
python3 -B records_crm.py stats
python3 -B records_crm.py list --limit 20 --offset 0
python3 -B records_crm.py search "预约" --tag VIP --outcome confirmed
python3 -B records_crm.py search "refund" --from 2026-12-01 --to 2026-12-31
```

Use a record's `id` from `list` or `search` for detail and export.

```sh
ID="paste-the-record-id-here"
python3 -B records_crm.py detail "$ID"
python3 -B records_crm.py export "$ID" --format markdown --output recap.md
python3 -B records_crm.py export "$ID" --format ics --output appointment.ics
python3 -B records_crm.py export "$ID" --format feishu
python3 -B records_crm.py export "$ID" --format wecom
```

## Recording layout

```text
Recordings/
  2026-12-28/
    incoming/
      call.wav
      transcript.jsonl
      metadata.json
    outgoing/
      voice.wav
      voice.txt
  audio-only.wav
```

The scanner walks subfolders in sorted order and indexes one record per WAV, including files in the root. It ignores symlink entries. Names are matched case-insensitively. Both sidecars are optional.

- For `call.wav` the transcript priority is `call.jsonl`, `call.txt`, `transcript.jsonl`, then `transcript.txt`. If a folder has one WAV and one text or JSONL file, that file can have any name.
- A folder's `metadata.json` and generic transcript are shared by any WAVs without their own matching data. Use separate folders for unrelated calls.
- The library `id` is a UUID derived from the absolute WAV path. Editing the recording preserves its ID. Moving or renaming the WAV gives it a new ID. The optional `call_id` is an external identifier and defaults to `id`.

### Metadata

All fields in this example are optional.

```json
{
  "call_id": "demo-42",
  "started_at": "2026-12-28T09:00:00+08:00",
  "timezone": "Asia/Shanghai",
  "phone": "+1 (202) 555-0117",
  "contact_name": "Example",
  "tags": ["VIP", "预约"],
  "reference_ids": ["REF-9042"],
  "summary": "Follow up on the service appointment"
}
```

Aliases include `id`, `phone_number`, and `name`. Use strings for phone numbers and identifiers. The clock comes from `started_at`, `timestamp`, `start_time`, or `created_at`, then the first valid JSONL turn timestamp, then WAV modification time. ISO 8601 strings and modern Unix seconds or milliseconds are accepted. Short numeric offsets in JSONL are ignored.

The default zone is `Asia/Shanghai` (UTC+08:00), matching the local analyzer. Use `"timezone": "UTC"` for UTC calendar days. Offset-aware timestamps are converted to the selected zone. Naive input uses that zone. Relative dates are anchored to the recorded clock, so indexing on a later day preserves the intended appointment.

### Transcript and enrichment

Use UTF-8 plain text or one JSON object per line. Speaker labels are optional. The JSONL reader accepts `speaker` or `role` and `text` or `content`.

```jsonl
{"speaker":"caller","timestamp":"2026-12-28T09:00:00+08:00","text":"Please book tomorrow at 3 PM."}
{"role":"assistant","content":"Confirmed. Order number A-12345. Cost $12.50."}
```

This example resolves to `confirmed`, `已确认`, `2026-12-29T15:00:00+08:00`, reference `A-12345`, and USD `12.50`. Amounts use decimal strings to preserve cents. A metadata summary takes priority. Otherwise, a single-line excerpt favors a booking, callback, order, or refund and includes the outcome badge. Summaries are capped at 160 characters.

The optional analyzer handles richer dates and conversation turns. If absent or if analysis raises an exception, a deterministic bilingual fallback recognizes common outcomes, explicit ISO dates, today and tomorrow, numeric clock times, identifiers, and USD/CNY amounts. It has limited language coverage. Review detected dates before sharing invites. Change the analyzer and run `index ROOT --force` to rebuild all cards.

| Outcome filter | Badge |
| --- | --- |
| `confirmed` | 已确认 |
| `rescheduled` | 已改期 |
| `declined` | 已拒绝 |
| `callback_needed` | 待回电 |
| `unresolved` | 待确认 |

## Audio and incremental indexing

- Integer PCM WAVs supported by Python's `wave` module are read in bounded chunks. Sample widths are 1, 2, 3, or 4 bytes. Duration is the unrounded frame count divided by sample rate. The original integers are retained.
- Each of 32 equal-time bins uses RMS across all samples and channels. The highest RMS maps to 1.0. Opposite-phase channels retain their energy. Clips shorter than 32 frames repeat frame values across the display. Silent and empty clips return 32 zeros.
- An unchanged signature skips audio and analysis. Signatures track selected filenames, inode, byte count, modification and status-change times, and analyzer availability. Sidecar-only edits reuse the cached audio measurements. `--force` rereads everything.
- Each scan replaces cards, tags, and FTS entries in one SQLite transaction. Readers can search the prior committed snapshot while indexing. Scans prune deleted recordings within the scanned root. For overlapping roots the most recent scan owns the path. Prefer consistent roots.
- Invalid or truncated audio appears in `errors` and has no searchable card. A transient file read failure or a detected write during scanning preserves the prior card for retry. Missing roots and failed directory walks abort the scan. Malformed metadata and bad JSONL rows are reported under the affected card's `warnings`.

The database and its SQLite side files contain readable transcripts, contact information and local paths. Keep the library and exported recaps in a private location. Indexing leaves the source files unchanged.

## RecordsView summary cards

Run `stats` to read all currently indexed recordings across all roots in a single SQLite snapshot. The totals are independent of the current search or page. For example, a library with three calls could return

```json
{
  "ok": true,
  "command": "stats",
  "total_recordings": 3,
  "total_duration_seconds": 187.625,
  "outcome_counts": {"confirmed": 2, "callback_needed": 1},
  "latest_indexed_at": "2026-12-28T14:03:02.123456+00:00"
}
```

- Durations are summed in seconds without display rounding. Outcome keys appear only for outcomes present in the library. In Swift, use `stats.outcomeCounts["confirmed", default: 0]` for a missing badge.
- `latest_indexed_at` is the most recent UTC time a current recording was added or updated. Skipping unchanged files leaves it unchanged. Removing the newest entry can move it back.
- An empty library returns zero totals, an empty dictionary and a null timestamp. Existing libraries recover durations from cached cards on first open. Historical index times remain unknown until those recordings are updated or rebuilt with `index ROOT --force`.

## Search behavior

`list` and `search` return cards newest first, breaking ties by `id`. Both accept `--tag`, `--outcome`, `--from`, `--to`, `--limit` (1–500, default 50) and `--offset` (default 0). Calendar days use inclusive `YYYY-MM-DD` boundaries in each recording's selected zone. Tags use case-insensitive exact matching.

SQLite FTS5 indexes summary, transcript, phone, references and contact name. Unicode normalization and case folding support full-width text and English prefixes. Han characters are indexed individually and searched as adjacent phrases, so `物`, `物流`, and `物流状态` all work within an unspaced sentence. Terms combine with AND. Search input is literal keyword text. Punctuation separates terms and FTS operators are never passed through. Phone digits support partial queries such as `0117`. A reference like `REF-9042` also matches `ref9042`.

## JSON bridge and exports

Commands print one UTF-8 JSON object on stdout. Success uses exit code 0 with `ok: true` and `command`. An index can succeed with per-file errors. Check `errors` before displaying a clean scan. Invalid arguments, missing records, and unavailable calendars return exit code 2 with `ok: false`, an `error` string, and a nullable `command`.

| Command | Additional success fields |
| --- | --- |
| `index` | Integer `discovered`, `added`, `updated`, `skipped`, `removed` and `errors` array of objects with `path` and `error` strings |
| `stats` | Integer `total_recordings`, numeric `total_duration_seconds`, dictionary `outcome_counts` and nullable ISO 8601 string `latest_indexed_at` |
| `list`, `search` | `records` array of cards, integer `total` before pagination, `limit`, `offset` |
| `detail` | `record` with the same card fields plus `transcript` as plain text |
| `export` | `id`, `format`, and `content` as a string for Markdown/ICS or an object for Feishu/WeCom |

Use `.convertFromSnakeCase` and decode timestamps as strings to accommodate date-only events. These Swift models support the summary header and paged list.

```swift
import Foundation

struct LibraryStats: Decodable {
    let totalRecordings: Int
    let totalDurationSeconds: Double
    let outcomeCounts: [String: Int]
    let latestIndexedAt: String?
}

struct CallCard: Decodable, Identifiable {
    struct Amount: Decodable { let currency, amount: String }
    let id, callId, wavPath, startedAt, phone, contactName: String
    let frameCount, sampleRate, sampleWidth, channels: Int
    let durationSeconds: Double
    let waveform: [Double]
    let outcome, outcomeBadge, summary: String
    let appointmentAt, transcript: String?
    let tags, referenceIds, warnings: [String]
    let amounts: [Amount]
}

struct Page: Decodable {
    let records: [CallCard]
    let total, limit, offset: Int
}

func decodeResponse<T: Decodable>(_ type: T.Type, from stdout: Data) throws -> T {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(type, from: stdout)
}
```

The `waveform` array always contains 32 finite values in 0.0–1.0. A missing appointment is JSON `null`. The exporter returns the payload inline even with `--output`. The optional output file receives the raw UTF-8 payload and must be new.

- Markdown includes the recap and CRM fields. The full transcript and file path stay out of the export.
- RFC 5545 calendars require a resolved appointment on a non-declined call. Timed events use UTC and default to 30 minutes. All-day events end on the exclusive next day. Calendars use a stable UID, CRLF, escaped text, and lines folded at 75 UTF-8 octets.
- Feishu returns an interactive card with `lark_md` content capped at 4000 UTF-8 bytes. WeCom returns a Markdown body capped at 4096 bytes. The app can submit `content` with its own HTTP client.

## Python API and tests

```python
from records_crm import RecordsCRM, export_record

with RecordsCRM("calls.sqlite3") as library:
    scan = library.index("Recordings")
    stats = library.stats()
    page = library.search("预约", tag="VIP", date_from="2026-12-01")
    if page["records"]:
        record = library.detail(page["records"][0]["id"])
        body = export_record(record, "feishu")
```

Use `library.search()` with no query to list calls. For direct inspection, `scan_recordings(root)` yields sources, `read_record(source)` builds a full record, and `read_wav(path)` returns just the audio fields.

The tests use synthetic audio and temporary databases. With Swift installed, the suite also runs a typed `JSONDecoder` check against actual CLI responses. Pytest is only needed for testing.

```sh
PYTHONPATH=/private/tmp/nlv/lib/python3.14/site-packages PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -B -m pytest -p no:cacheprovider -q test_records_crm.py
```
