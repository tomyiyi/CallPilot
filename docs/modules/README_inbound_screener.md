# Inbound call screener

`inbound_screener.py` accepts a caller ID and finalized Chinese or English transcript turns. It returns JSON decisions for a desktop copilot. It runs locally on Python 3.10+ using only the standard library, including SQLite. The host provides caller ID, speech recognition, prompt playback, and call control.

## Try a call

This example uses an in-memory database and leaves no database file behind.

```sh
python3 inbound_screener.py --db :memory: screen '+1 (202) 555-0100' 'Your parcel' '在楼下'
```

The desktop sees **快递外卖 80% · 响铃**. The final JSON packet looks like this, with a different ID and UTC timestamp for each call.

```json
{
  "call_id": "11111111111111111111111111111111",
  "created_at": "2026-01-01T12:00:00+00:00",
  "number": "12025550100",
  "policy": "unknown",
  "state": "DECIDED",
  "state_path": ["GREETING", "COLLECTING_INTENT", "CLASSIFIED", "DECIDED"],
  "turns": 2,
  "reason": "matched",
  "category": "delivery_courier",
  "confidence": 0.8,
  "risk": "low",
  "evidence": ["parcel", "楼下"],
  "conclusive": true,
  "recommended_action": "allow_ring",
  "override_actions": ["allow_ring", "take_message", "block_hangup"],
  "action": "allow_ring",
  "silent": false,
  "overridden": false,
  "urgency_level": "medium",
  "suggested_buttons": [
    {"id": "allow_ring", "label_zh": "响铃"},
    {"id": "take_message", "label_zh": "留言"},
    {"id": "block_hangup", "label_zh": "静默挂断"}
  ],
  "summary_zh": "快递外卖 80% · 响铃"
}
```

## CLI and rules

Use a shared file for persistence across processes. This shell example uses a temporary directory and fictional numbers.

```sh
export INBOUND_SCREENER_DB="$(mktemp -d)/calls.sqlite3"
python3 inbound_screener.py rules add 12025550100 vip
python3 inbound_screener.py rules add 12025550101 whitelist
python3 inbound_screener.py rules add 12025550102 blocklist
python3 inbound_screener.py rules list
python3 inbound_screener.py check '+1 (202) 555-0100'
python3 inbound_screener.py screen 12025550102
python3 inbound_screener.py screen 12025550103 '我是公安局的' '你的账户已冻结' --max-turns 3 --timeout 15
python3 inbound_screener.py history --limit 2
python3 inbound_screener.py rules remove 12025550101
```

The CLI uses `--db PATH`, then `INBOUND_SCREENER_DB`, then `inbound_screener.sqlite3` in the working directory. Commands print one JSON value to stdout, except for live events and help. Invalid arguments and database errors return a JSON `error` and exit status 2.

| Policy | Pre-answer `check` action | What `screen` does |
| --- | --- | --- |
| `vip`, `whitelist` | `allow_ring` | Ring immediately without a greeting |
| `blocklist` | `block_hangup` | Reject silently without a greeting |
| Unknown or hidden | `screen` | Collect intent and decide |

`check` performs one indexed lookup and writes no history. `screen` performs that check itself and records one final decision, including bypasses. `rules add` replaces the rule for that number. Changes apply to future calls. Numbers use the full digit string with formatting and international `+` or `00` removed. Include the country code consistently. There is no suffix matching. Use `anonymous` for a withheld number. Hidden numbers cannot be added to rules.

### Transfer rules between devices

Continue in the same shell with the temporary database above.

```sh
backup="$(dirname "$INBOUND_SCREENER_DB")/rules.json"
python3 inbound_screener.py rules export "$backup"
python3 inbound_screener.py --db "$INBOUND_SCREENER_DB.copy" rules import "$backup"
python3 inbound_screener.py --db "$INBOUND_SCREENER_DB.copy" rules import "$backup"
```

The export is a UTF-8 array in the same format as `rules list`, sorted by normalized number. Each object has exactly two string fields, `number` and `kind`. Only rules are exported. Protect the file as private contact data. The exporter flushes and syncs a temporary file in the destination directory, then atomically replaces the target. It reports `{"exported": 2}` for this example.

Import merges in one transaction. Existing local rules win. For repeated numbers within the file, the first valid record wins after normalization. An invalid record rolls back the entire import. The example returns `{"imported": 2, "skipped": 0}` on the first import and `{"imported": 0, "skipped": 2}` on replay. Use `rules add` to explicitly change a rule. Python callers can use `engine.export_rules(path)` and `engine.import_rules(path)`.

## Live screening and override

```sh
printf '%s\n' '我是快递' '请给我验证码' | python3 inbound_screener.py --db :memory: screen anonymous --live --timeout 10
```

In `--live` mode the CLI reads one plain UTF-8 caller turn per line. It flushes one JSON object per event. Play each `prompt` and stop at `state == "DECIDED"`. All events share a `call_id`. Known numbers produce only the decision. The example above ends with **疑似诈骗 91% · 静默挂断**.

Display `summary_zh` and render `suggested_buttons` in array order. Each button has a stable `id` from `override_actions` and a Chinese `label_zh`. The current action appears first. Pass the selected ID to `engine.override(call_id, action)`. The CLI equivalent for a persisted call is `python3 inbound_screener.py history --override CALL_ID take_message`. Substitute the ID from the packet. The updated packet keeps the original recommendation and urgency while updating the action, button order, card, and history entry. Future rules stay unchanged. Apply the chosen action in the host before disconnecting. An override cannot restore an ended call.

| `urgency_level` | Desktop attention priority |
| --- | --- |
| `critical` | Conclusive personal emergency |
| `high` | VIP or conclusive scam warning |
| `medium` | Whitelist, conclusive delivery or property call |
| `low` | Blocklist, marketing, business, or unresolved call |

Urgency controls notification priority. Honor `silent` independently. All final decisions and history entries, including entries saved before these fields were added, use the same format. Pre-answer checks and prompts have separate schemas.

### SwiftUI decoding

Use Foundation's `.convertFromSnakeCase` for keys such as `label_zh` and `call_id`. The popup can decode just the fields it displays. Pass one complete `DECIDED` JSON object as `Data`.

```swift
import Foundation

enum Urgency: String, Decodable { case low, medium, high, critical }
struct Choice: Decodable, Identifiable {
    let id: String
    let labelZh: String
}
struct CallPopup: Decodable {
    let callId, summaryZh, action: String
    let silent: Bool
    let urgencyLevel: Urgency
    let suggestedButtons: [Choice]
}

func decodePopup(_ data: Data) throws -> CallPopup {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(CallPopup.self, from: data)
}
```

## Python integration

```python
from inbound_screener import InboundScreener, classify

with InboundScreener() as engine:
    engine.add_rule("12025550100", "whitelist")
    assert engine.check("12025550100")["action"] == "allow_ring"

    call = engine.start_call("12025550103", max_turns=3, timeout_seconds=15)
    event = call.packet or call.greet()
    for turn in ["我是物业", "明天检修"]:
        if event["state"] == "DECIDED":
            break
        event = call.feed(turn)
    packet = call.finish()
    assert packet["category"] == "property_utility"
    chosen = engine.override(packet["call_id"], "take_message")
    assert engine.history(1) == [chosen]

    # Batch mode accepts a single string or an iterable of ready turns.
    assert engine.screen("anonymous", "Family emergency")["action"] == "allow_ring"

assert classify(["Your parcel", "在楼下"])["evidence"] == ["parcel", "楼下"]
```

The Python constructor defaults to `:memory:`. Pass a file path to persist rules and history. Reuse the connection on its owning thread. Use `start_call` for live audio and `screen` for readily available turns. The batch API cannot interrupt a blocking input iterator.

- An unknown call starts in `GREETING`. Calling `greet()` once begins `COLLECTING_INTENT`. Each `feed(text)` yields another prompt or a decision. `CLASSIFIED` is transient and recorded in `state_path`. Policy bypasses go straight to `DECIDED`.
- The default budget is three caller turns and 20 seconds from session creation. Schedule `poll()` on silence using `remaining_seconds`. It returns `None` while waiting. A turn arriving at or after the monotonic deadline is ignored. The live CLI handles the timer itself.
- Each submitted turn consumes one attempt. Empty text, `None`, and silence markers produce `input_status: "silence"` on the retry prompt. Punctuation, corrupt UTF-8, and common noise markers produce `"garbled"`. Rejected turns contribute no evidence and preserve earlier matches.
- The limit is **4096 UTF-8 bytes per turn**, excluding the live line ending. An oversized turn is discarded in full and produces `"oversized"` on retry. The live reader drains the remaining bytes of that line in bounded chunks. These checks also apply to `classify()` and batch screening. If no attempts remain, the session returns a final `take_message` decision directly.
- `finish()` signals end of input. Both `finish()` and `poll()` return the existing packet after completion. Do not feed more turns after a decision. Reasons are `policy`, `matched`, `max_turns`, `timeout`, and `end_of_input`.

## Decision policy

| Conclusive category | Typical evidence | Recommended action |
| --- | --- | --- |
| `delivery_courier` | 快递 + 楼下, parcel + downstairs | `allow_ring` |
| `property_utility` | 物业 + 维修, water leak | `allow_ring` |
| `personal_urgent` | 家人 + 很急, family emergency | `allow_ring` |
| `business_inquiry` | 合作, meeting | `take_message` |
| `telemarketing_spam` | 低息贷款, extended warranty | `block_hangup` |
| `scam_suspicious` | 验证码, wire money | `block_hangup` |

The classifier normalizes Unicode, case, spacing, and hyphens. English terms use word boundaries. Each weighted phrase group contributes once across all turns. Evidence contains the first normalized match per group for the winning category. Repetition and overlapping phrases within a category cannot inflate the score.

A score of 4 or more is sufficient for fraud, then spam, in that priority order. Other categories require at least 4 points, a lead of 2 points, and no fraud signal. The first conclusive turn ends screening. `classify()` scores all supplied turns independently of the session limits. Confidence is a heuristic, `0.36 + 0.11 × points`, capped at 0.99 for clear results and 0.69 otherwise. It has no statistical calibration. Unresolved calls take a message when the budget or input ends. With no evidence the category is `null`, confidence is zero, and risk is `unknown`.

Caller IDs can be spoofed and keyword matches can misread speech. Use trusted caller ID sources and keep manual controls available. The SQLite file contains normalized caller IDs, rules, timestamps, matched vocabulary, and decision metadata in plaintext. Protect the file accordingly. The engine stores no audio or full transcripts. Use stdin for live transcripts to avoid placing them in shell history.

## Tests

Pytest is needed only for development. Run the suite from the directory containing these files.

```sh
python3 -B -m pytest -p no:cacheprovider -q test_inbound_screener.py
```

The tests use in-memory databases and pytest temporary directories. They exercise both Python and CLI paths, including cross-process persistence, failed exports, import rollback, noisy input, and silent live calls. When `swift` is available, the suite runs a Foundation `JSONDecoder` test on complete CLI decisions. Only that test skips on hosts without Swift.
