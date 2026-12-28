# Post-call analyzer for Python voice assistants

`postcall_analyzer.py` is a deterministic, offline post-call pipeline for Python 3.10 and newer. It uses only the standard library. The same transcript, reference clock, and options produce the same JSON recap, Markdown card, webhook body, and calendar UID.

## Capabilities

- Reads plain text or speaker-labelled JSONL
- Understands Chinese and English caller and assistant labels
- Resolves ISO dates, Chinese dates and numerals, weekday phrases, AM/PM phrases, UTC offsets, and relative dates
- Separates appointments from promises and follow-up actions
- Classifies the call as `confirmed`, `rescheduled`, `declined`, `callback_needed`, or `unresolved`
- Extracts order, tracking, and ticket identifiers
- Normalizes CNY and USD amounts to two decimal places
- Produces RFC 5545 calendars with CRLF line endings, UTF-8 octet folding, escaped TEXT properties, a deterministic UID, and an Asia/Shanghai `VTIMEZONE`
- Produces ready-to-send request bodies for Feishu interactive cards, WeCom Markdown, and Notion page creation
- Has no network calls and does not need credentials

The parser is intentionally conservative. An undated relative phrase is retained as an action or warning, and cannot create an invitation. A date in ordinary background information, such as an expiry date, is not treated as an appointment. A booking that is later cancelled has no calendar export.

## Python API

```python
from postcall_analyzer import analyze, generate_ics, render_markdown, webhook_payload

transcript = """
Caller: Please move my appointment to tomorrow at 3:30 PM.
Assistant: Confirmed. I will email the receipt tonight.
"""

recap = analyze(
    transcript,
    now="2026-12-31T21:15:00+08:00",
    timezone="Asia/Shanghai",
    call_id="desktop-call-42",
)
print(recap["outcome"])
print(render_markdown(recap))

if recap["appointment"]:
    ics_bytes = generate_ics(recap, duration=30, location="Room A").encode("utf-8")

feishu_body = webhook_payload(recap, "feishu")
wecom_body = webhook_payload(recap, "wecom")
notion_body = webhook_payload(
    recap,
    "notion",
    page_id="00000000-0000-4000-8000-000000000001",
)
```

### `analyze`

`transcript` accepts a string. Use `format="text"`, `format="jsonl"`, or the default `format="auto"`.

The optional `now` value is the call's reference clock. It is required for relative dates in plain text. When it is absent, the first parseable JSONL `timestamp` is used. A timestamp can be an ISO string or a Unix value in seconds or milliseconds. Short numeric JSONL timestamps are treated as elapsed call offsets and do not invent a calendar date.

`timezone` accepts `Asia/Shanghai` or `UTC`. Naive `now` values are interpreted in that zone. The result contains these stable top-level fields.

- `call_id`
- `turn_count`
- `timezone`
- `reference_time`
- `outcome`
- `appointment` with `start`, `raw`, and `speaker`
- `promises`
- `references` with `type` and `id`
- `amounts` with `currency` and `amount`
- `actions` with `text`, `owner`, and optional `due`
- `warnings`
- `booking_record` for direct CallPilot Bookings-tab ingestion

`booking_record` always contains the same six JSON fields. `title` is `Appointment`, `Callback`, or `Post-call follow-up`. `scheduled_at` is the resolved appointment ISO timestamp or `null`. `reference_id` prefers an order ID, then a ticket ID, then a tracking ID. `status_zh` maps the outcome to `已确认`, `已改期`, `已拒绝`, `待回电`, or `待确认`. `notes` is plain text and `has_ics` is true only when a resolved appointment can produce an invite.

When a source ID is not supplied, `call_id` is a UUID5 derived from the normalized transcript and reference options. Supplying a stable desktop call ID is recommended when an external system owns one.

### `generate_ics`

The function accepts a recap with a resolved appointment. The default duration is 30 minutes. Timed Shanghai events contain `TZID=Asia/Shanghai` and an explicit fixed-offset `VTIMEZONE`. UTC output uses `Z` values. All-day events use an exclusive next-day `DTEND`. `summary`, `location`, and `description` are escaped as RFC 5545 TEXT values. Lines are folded at 75 UTF-8 octets.

A declined call or an appointment without a resolved date raises `ValueError`.

### `webhook_payload`

Supported platform names are `feishu`, `wecom`, and `notion`.

- Feishu returns an `interactive` card with a Markdown-compatible `lark_md` element and a 4000-byte content limit.
- WeCom returns a `markdown` message with a 4096-byte content limit.
- Notion returns a page-creation body. It needs a UUID `page_id`, chunks page paragraphs at 1000 Unicode characters, and does not contain a token or URL.

These functions create bodies only. The caller's HTTP client is responsible for the webhook URL, authentication, retries, and sending.

## JSON CLI

The CLI reads UTF-8 input from a file argument, `--input`, or standard input. Every successful command prints one JSON object on one line. Errors also print JSON and exit with status 2.

```sh
# Extract a recap and Markdown card
python3 postcall_analyzer.py analyze --now 2026-12-31T21:15:00+08:00 call.txt

# Read JSONL, build an invite, and write its exact bytes
python3 postcall_analyzer.py ics call.jsonl \
  --format jsonl \
  --ics-timezone UTC \
  --duration 45 \
  --summary "Support appointment" \
  --output appointment.ics

# Build a Feishu request body
python3 postcall_analyzer.py webhook --platform feishu --now 2026-12-31T21:15:00+08:00 call.txt

# Build a Notion page request body
python3 postcall_analyzer.py webhook \
  --platform notion \
  --page-id 00000000-0000-4000-8000-000000000001 \
  call.txt
```

Useful common options are `--format`, `--now`, `--timezone`, `--call-id`, and `--input`. The `ics` command adds `--ics-timezone`, `--duration`, `--summary`, `--location`, `--description`, and `--output`.

The CLI refuses to overwrite the input transcript when the output path is the same file.

## JSONL shape

Each nonblank line is one JSON object with a caller or assistant speaker and text. `role` and `content` are accepted aliases. Malformed or unsupported JSONL lines are skipped so a desktop post-call job can still produce a valid recap from the remaining turns. Call `parse_transcript(..., strict=True)` when an ingestion job needs validation failures instead.

```json
{"speaker":"caller","timestamp":"2026-12-31T13:15:00Z","text":"Please book tomorrow at 3 PM."}
{"speaker":"assistant","text":"Confirmed. Order number A-12345."}
```

Plain text may use labels such as `Caller:`, `Assistant:`, `客户：`, `客服：`, `来电人：`, or `助手：`. Unlabelled lines remain usable, with speaker set to `unknown`.

## Verification

The repository test module contains 131 offline pytest tests. It covers bilingual extraction, relative and explicit dates, timestamp anchoring, references, money, outcomes, follow-up ownership, rescheduling precedence, malformed JSONL recovery, the CallPilot booking record, Markdown escaping, RFC 5545 escaping and UTF-8 folding, UTC and Shanghai events, stable UIDs, all-day events, webhook schemas and byte limits, CLI JSON output, and failure handling.

The CLI output for `analyze`, `ics`, and `webhook` is passed through a Swift `JSONDecoder` regression test when Swift is installed. The test decodes every value recursively, including Unicode text, escaped CRLF calendar content, nulls, arrays, and objects.

Run it with an installed pytest executable. For example

```sh
python3 -m pytest -q test_postcall_analyzer.py
```

The implementation itself has no third-party runtime dependency.
