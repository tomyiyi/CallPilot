# Local contacts for a voice dialer

`contacts_store.py` uses Python 3.10+ and the standard library. It stores contacts in SQLite, finds candidates and binds one selected contact to a script. It makes no network requests and places no calls.

## Try the CLI

This example uses a new temporary directory and a fictional number. The first contact in this fresh database gets ID 1. In an app, use the ID the user selected from the results.

```sh
work=$(mktemp -d)
contacts() { python3 -B contacts_store.py --db "$work/contacts.sqlite3" "$@"; }

contacts add --name 'Parcel Desk' --phone '+1 (202) 555-0100' \
  --alias Dispatch --tag courier --tag support --slots '{"order_id":"0007"}'
contacts list
contacts search disptach --limit 5
contacts render 1 'Hello {{name}}, order {{order_id}} is at {{address|reception}}.'
contacts render 1 'Deliver to {{address}}.' --slots '{"address":"Desk A"}'
contacts presets --lang zh
contacts update 1 --add-tag '常用快递' --slots '{"address":"前台"}'
contacts search '快递'
contacts render 1 --preset courier_dropoff --lang zh
contacts render 1 --preset support_refund --lang en
contacts export "$work/backup.json"
contacts import "$work/backup.json" --conflict merge
contacts delete 1
```

The first render produces this response.

```json
{"ok":true,"id":1,"phone":"+12025550100","text":"Hello Parcel Desk, order 0007 is at reception."}
```

## Pick a contact and scenario

Load `presets --lang zh` for simplified Chinese or `presets --lang en` for English (the default). This command works without a database. Use each preset's stable `id` as the menu item ID and display its localized `title`. After contact selection, pass the scenario ID and the same language to `render`. For example, the Chinese drop-off request above produces

```json
{"ok":true,"id":1,"phone":"+12025550100","text":"Parcel Desk，您好！请把我的快递放在前台，谢谢！"}
```

| Scenario ID | English title | Chinese title | Required slots |
| --- | --- | --- | --- |
| `courier_dropoff` | Package drop-off | 快递投放 | `name` (from contact), `address` |
| `booking_reservation` | Table reservation | 餐厅订位 | `party_size`, `date`, `time` |
| `support_refund` | Order refund | 订单退款 | `order_id` |
| `property_repair` | Repair request | 物业报修 | `address`, `issue` |

Each menu item includes its literal `template` and `required_slots` in first-use order. The latter names all required placeholders, including any already filled by the contact. Presets use the same strict rules as manual templates. The app can render immediately if all slots are present. Otherwise, prompt for the keys in the error response and pass one-call values via `render ID --preset SCENARIO --slots JSON`. Slot text is spoken as provided, so use the desired language for dates, times and addresses.

## Edit a saved contact

`update ID` preserves the contact ID and omitted fields. Each edit and its search index changes commit in one transaction. The CLI accepts any combination of these options.

- `--slots '{"order_id":"0012"}'` replaces only the supplied keys. JSON null stays stored and counts as missing at render time. Repeat `--remove-slot KEY` to delete keys. Slot names are case-sensitive.
- Repeat `--add-tag TAG` (or `--tag TAG`) and `--remove-tag TAG` for case-insensitive tag edits. Existing order and spelling are preserved.
- `--name NAME` and `--phone NUMBER` change the corresponding fields with the usual validation.

Removing an absent key or tag is harmless. Empty edits and attempts to set and remove the same key or tag return `invalid_input`. Independent writers can patch different slots without overwriting each other's changes. When two writers set the same key, the last committed value wins.

## SwiftUI process contract

Pass the script and each argument as separate entries in `Process.arguments`. Run the process off the main thread, pipe stdout and decode its single JSON object even on exit 1. Pass global flags before the subcommand. With no `--db`, the path is `contacts.sqlite3` in the working directory. Use an absolute path in a private application support directory for a desktop app.

| Command | Fields returned with `"ok": true` and exit 0 |
| --- | --- |
| `add --name NAME --phone NUMBER [--alias ALIAS] [--tag TAG] [--slots JSON]` | `contact` with its new integer `id`. Repeat `--alias` and `--tag` for multiple labels. |
| `update ID [options]` | Full updated `contact` with the original ID |
| `list [--limit N]` | `contacts` in ID order, all by default |
| `search QUERY [--limit N]` | `contacts` in match order, at most 20 by default |
| `presets [--lang LANG]` | `lang` and an array of `presets` |
| `render ID TEMPLATE [--slots JSON]` | `id`, canonical `phone` and complete `text` |
| `render ID --preset SCENARIO [--lang LANG] [--slots JSON]` | Same fields as manual rendering. Supply exactly one template or scenario. |
| `import PATH [--conflict POLICY]` | Counts for `added`, `skipped`, `overwritten` and `merged` |
| `export PATH` | `exported` count |
| `delete ID` | `deleted` boolean, false if already absent |

Use `--help` for human-readable help. Input, lookup and storage errors return exit 1 with `ok` false, a stable `error` code and a diagnostic `message`. Codes are `invalid_input`, `duplicate_phone`, `not_found`, `storage_error` and `missing_slots`. For example, rendering `{{address}} {{order_id}} {{address}}` with neither value available returns

```json
{"ok":false,"error":"missing_slots","message":"Missing slots: address, order_id","missing":["address","order_id"]}
```

Have the user choose a result, then call `render` with that ID. For `missing_slots`, prompt for the listed fields and retry with a JSON object in `--slots`. Enable dialing only after a successful render. Use the returned phone and text together. Several contacts can share the same final four digits.

### Decoding with Foundation

Use `JSONDecoder` with its default key strategy. Decode contact IDs as `Int64`, preset IDs and phone numbers as `String`, and tags and aliases as `[String]`. Use a mixed scalar enum for `slots` to preserve strings, numbers, booleans and nulls. Keep values such as long order identifiers or leading-zero digits in strings. Set a coding key for `required_slots` if the Swift property is named `requiredSlots`.

`test_swift_jsondecoder_reads_cli_stdout` in `test_contacts_store.py` contains working Swift `Decodable` types. It sends original CLI stdout to Foundation and checks decoded data, including Chinese text, emoji and an empty contacts array. The success and failure payloads have different fields. Use the exit code or decode `ok` first to choose the appropriate model.

The database and backups are plaintext. Command arguments may appear in process listings or shell history. Keep contact data out of logs and use the in-process API when command-line exposure is unsuitable.

## Python API

```python
from contacts_store import ContactStore, MissingSlotsError, list_presets

with ContactStore(":memory:", default_country_code="1") as store:
    desk = store.add("Parcel Desk", "202-555-0100", aliases=["Dispatch"],
                     tags=["courier"], slots={"order_id": "0007"})
    store.update(desk["id"], tags=["courier", "support"])
    selected = store.search("disp")[0]  # Single example contact
    template = "{{name}} / {{order_id}} / {{address}} / {{tail_digits}}"
    try:
        text = store.render(selected["id"], template)
    except MissingSlotsError as exc:
        assert exc.missing == ["address"]
        text = store.render(selected["id"], template, {"address": "Desk A"})
    assert text == "Parcel Desk / 0007 / Desk A / 0100"
    store.update(desk["id"], slot_updates={"address": "前台"}, add_tags=["常用快递"])
    assert list_presets("zh")[0]["id"] == "courier_dropoff"
    assert store.render(desk["id"], preset="courier_dropoff", lang="zh") == (
        "Parcel Desk，您好！请把我的快递放在前台，谢谢！"
    )
    assert store.get(desk["id"]) == store.list()[0]
    assert store.delete(desk["id"])
```

Use a file path for persistence and one store per thread. The context manager closes the connection. Each write is transactional. `add`, `get` and `update` return independent dictionaries with `id`, `name`, `phone`, `aliases`, `tags` and `slots`. In Python, `update(id, slots=..., tags=...)` replaces the supplied collections. For individual edits, use `slot_updates`, `remove_slots`, `add_tags` and `remove_tags`. If combined, field replacements run first. IDs are local and immutable. Missing reads, updates and renders raise `ContactNotFound`. Duplicate phone writes raise `DuplicatePhoneError`.

### Number and search rules

- `normalize_phone` accepts international numbers starting with `+` or `00`. It removes spaces, parentheses, dots and hyphens. The stored E.164 form is `+` followed by 7–15 ASCII digits starting with a nonzero digit. This length rule is a dialer safeguard. The module does not validate national numbering plans or support extensions.
- For national input, supply a 1–3 digit calling code via `default_country_code` or global `--country-code`. Pass the national significant digits, removing any domestic trunk prefix that is omitted internationally. Explicit international input takes precedence.
- Tags serve as categories such as `courier`, `property`, `support` and `medical`. Tags and aliases retain their first spelling and order after trimming and case-insensitive deduplication.
- Search folds case and accents, indexes full labels and individual words, and ranks exact phone suffixes first, followed by exact terms and prefixes. Four-digit suffix searches preserve leading zeros. Numeric queries skip fuzzy matching.
- Queries containing CJK characters match literal substrings anywhere in names, aliases and tags, even for one or two characters. Both `顺丰` and `快递` match `南门顺丰快递站`. Exact terms and prefixes rank ahead of interior matches. CJK queries skip typo matching.
- If room remains, English queries of at least three characters also match substrings and then prefixes with one insertion, deletion, substitution or adjacent swap. Substring and fuzzy matching scan search terms. They never search slot values. Results are deduplicated by ID. Blank queries return the first contacts in ID order. Limits must be positive.

### Template rules

`render_template(template, slots)` and `store.render(id, template, overrides=None)` accept `{{slot}}` and `{{slot|default}}`. Names are case-sensitive Python identifiers. Defaults are trimmed literal text and may be empty. Values are inserted once. Nested placeholders and unmatched double-brace delimiters raise `ValueError`.

The store supplies `name` and the phone's last four digits as `tail_digits`. Saved slots override these defaults, and one-call overrides take precedence without changing the contact. The store always binds `phone` to the saved number. Values must be JSON scalars. Use strings for leading zeros. Missing, null and blank values use the fallback when present. Zero and false are valid values.

Strict rendering reports every missing required key once in first-use order via `MissingSlotsError.missing`. For a preview, `render_template(template, slots, strict=False)` leaves missing placeholders intact.

## Backup and conflict policies

`store.export_json(path)` writes a versioned UTF-8 document with local IDs omitted. It flushes and syncs a temporary file in the destination directory before replacing the target atomically. Create the parent directory first. A failed write or replacement leaves an existing backup intact.

```json
{
  "version": 1,
  "contacts": [
    {
      "name": "Parcel Desk",
      "phone": "+12025550100",
      "aliases": ["Dispatch"],
      "tags": ["courier", "support", "常用快递"],
      "slots": {"order_id": "0007", "address": "前台"}
    }
  ]
}
```

`store.import_json(path, conflict="skip")` accepts this document or a bare array. Only `name` and `phone` are required per contact. Incoming IDs are ignored. The normalized phone identifies a conflict, including duplicates earlier in the same file. All records are validated, and one invalid record rolls back the batch.

| Policy | Existing contact |
| --- | --- |
| `skip` | Keep the local record unchanged. This is the default. |
| `overwrite` | Keep the local ID and replace every other field. Omitted collections become empty. |
| `merge` | Keep the local ID and name, add a differing incoming name as an alias, combine aliases and tags, and let incoming slot values win on key collisions. |

## Verification

Only the test suite requires pytest. Run it from the directory containing these files.

```sh
python3 -B -m pytest -p no:cacheprovider -q test_contacts_store.py
```

The tests use synthetic records and temporary databases. They cover CLI subprocesses, bilingual presets, strict binding, CJK and English search, concurrent readers and writers, rollback, and simulated export failures. The Foundation integration test runs when `swift` is on `PATH` and skips otherwise. The CLI example above also works as a smoke test with only the standard library.
