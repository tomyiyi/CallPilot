"""Local voice-dialer contacts, slot binding and a JSON command line interface."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unicodedata


class MissingSlotsError(ValueError):
    """All required slots still missing, in first-use order."""

    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__("Missing slots: " + ", ".join(missing))


class ContactNotFound(LookupError):
    pass


class DuplicatePhoneError(ValueError):
    pass


def _country_code(code: str | None) -> str | None:
    if code is None:
        return None
    if not isinstance(code, str) or not re.fullmatch(r"\+?[1-9][0-9]{0,2}", code):
        raise ValueError("Expected a 1–3 digit country calling code")
    return code.lstrip("+")


def normalize_phone(phone: str, default_country_code: str | None = None) -> str:
    """Accept +/00 international notation or national digits with an explicit code."""
    code = _country_code(default_country_code)
    if not isinstance(phone, str):
        raise ValueError("Phone must be a string")
    number = re.sub(r"[\s().-]", "", phone)
    if number.startswith("00"):
        number = "+" + number[2:]
    elif not number.startswith("+"):
        if not code or not number:
            raise ValueError("Use + or 00 for international numbers or specify a country code")
        number = "+" + code + number
    if not re.fullmatch(r"\+[1-9][0-9]{6,14}", number):
        raise ValueError("Expected 7–15 international digits with a nonzero first digit")
    return number


def _text(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{field} must be a nonempty string without NUL")
    return value.strip()


def _labels(values: list[str], field: str) -> list[str]:
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{field} must be an array of strings")
    unique = {}
    for value in values:
        label = _text(value, field)
        unique.setdefault(label.casefold(), label)
    return list(unique.values())


def _slots(values: dict) -> dict:
    if not isinstance(values, dict):
        raise ValueError("Slots must be an object")
    for key, value in values.items():
        if not isinstance(key, str) or not key.isidentifier():
            raise ValueError("Slot names must be identifiers")
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise ValueError("Slot values must be JSON scalars")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("Slot numbers must be finite")
    return values


_PLACEHOLDER = re.compile(r"{{([^{}|]*)(?:\|([^{}]*))?}}")

# Keep each pair together so both languages use the same scenario ID.
_PRESETS = {
    "courier_dropoff": {
        "en": ("Package drop-off", "Hi {{name}}, please leave my package at {{address}}. Thank you!"),
        "zh": ("快递投放", "{{name}}，您好！请把我的快递放在{{address}}，谢谢！"),
    },
    "booking_reservation": {
        "en": ("Table reservation",
               "Hello, could I book a table for {{party_size}} on {{date}} at {{time}}?"),
        "zh": ("餐厅订位", "您好，想预订{{date}}{{time}}的{{party_size}}人桌，请问还有位吗？"),
    },
    "support_refund": {
        "en": ("Order refund", "Hello, how can I get a refund for order {{order_id}}?"),
        "zh": ("订单退款", "您好，我想为订单{{order_id}}申请退款，请问怎么办理？"),
    },
    "property_repair": {
        "en": ("Repair request",
               "Hello, I need a repair at {{address}}. The issue is {{issue}}. When can someone come?"),
        "zh": ("物业报修", "您好，{{address}}需要报修，问题是{{issue}}。请问什么时候能来处理？"),
    },
}


def list_presets(lang: str = "en") -> list[dict]:
    """Return localized menu entries with required keys in template order."""
    if lang not in ("en", "zh"):
        raise ValueError("Expected en or zh")
    entries = []
    for key, translations in _PRESETS.items():
        title, template = translations[lang]
        required = dict.fromkeys(
            m[1].strip() for m in _PLACEHOLDER.finditer(template) if m[2] is None
        )
        entries.append({"id": key, "title": title, "template": template,
                        "required_slots": list(required)})
    return entries


def _resolve_template(template: str | None, preset: str | None, lang: str) -> str:
    if (template is None) == (preset is None):
        raise ValueError("Specify exactly one template or preset")
    if template is not None:
        return template
    if not isinstance(preset, str) or preset not in _PRESETS:
        raise ValueError("Unknown preset")
    if lang not in _PRESETS[preset]:
        raise ValueError("Expected en or zh")
    return _PRESETS[preset][lang][1]


def render_template(template: str, slots: dict, *, strict: bool = True) -> str:
    """Substitute once. Unresolved placeholders remain intact in preview mode."""
    if not isinstance(template, str):
        raise ValueError("Template must be a string")
    _slots(slots)
    missing = {}
    parts = []
    end = 0
    for match in _PLACEHOLDER.finditer(template):
        literal = template[end:match.start()]
        key, default = match.groups()
        key = key.strip()
        if "{{" in literal or "}}" in literal or not key.isidentifier():
            raise ValueError("Malformed template placeholder")
        parts.append(literal)
        value = slots.get(key)
        if value is not None and str(value).strip():
            parts.append(str(value))
        elif default is not None:
            parts.append(default.strip())
        else:
            missing[key] = None
            parts.append(match.group())
        end = match.end()
    if "{{" in template[end:] or "}}" in template[end:]:
        raise ValueError("Unmatched template delimiter")
    if missing and strict:
        raise MissingSlotsError(list(missing))
    return "".join(parts) + template[end:]


def _bind(contact: dict, template: str, overrides: dict | None) -> str:
    slots = {"name": contact["name"], "tail_digits": contact["phone"][-4:]}
    slots.update(contact["slots"])
    if overrides is not None:
        slots.update(_slots(overrides))
    slots["phone"] = contact["phone"]
    return render_template(template, slots)


def _fold(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).split())


# Han (including extensions), kana and Hangul. Match anywhere in unsegmented text.
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
                  r"\u3040-\u30ff\u1100-\u11ff\uac00-\ud7af]")


def _terms(contact: dict) -> set[str]:
    terms = set()
    for label in [contact["name"], *contact["aliases"], *contact["tags"]]:
        term = _fold(label)
        terms.add(term)
        terms.update(re.findall(r"\w+", term))
    return terms


def _one_edit_prefix(query: str, term: str) -> bool:
    """Allow one insertion, deletion, replacement or adjacent swap in a prefix."""
    if len(term) < len(query) - 1:
        return False
    for i, char in enumerate(query):
        if i == len(term):
            return True
        if char != term[i]:
            return (
                term.startswith(query[i + 1:], i)
                or term.startswith(query[i:], i + 1)
                or term.startswith(query[i + 1:], i + 1)
                or (query[i:i + 2] == term[i:i + 2][::-1]
                    and term.startswith(query[i + 2:], i + 2))
            )
    return True


_SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT NOT NULL UNIQUE,
    aliases TEXT NOT NULL,
    tags TEXT NOT NULL,
    slots TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS contacts_tail ON contacts(substr(phone, -4));
CREATE TABLE IF NOT EXISTS contact_terms (
    term TEXT NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    PRIMARY KEY (term, contact_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS terms_by_contact ON contact_terms(contact_id);
"""


def _contact(row: sqlite3.Row) -> dict:
    result = dict(row)
    for field in ("aliases", "tags", "slots"):
        result[field] = json.loads(result[field])
    return result


def _check_id(contact_id: int) -> None:
    if type(contact_id) is not int or not 0 < contact_id < 2**63:
        raise ValueError("Expected a positive SQLite contact ID")


def _check_limit(limit: int) -> None:
    if type(limit) is not int or limit <= 0 or limit >= 2**63:
        raise ValueError("Limit must be a positive integer")


class ContactStore:
    """One SQLite connection per store. Use as a context manager or call close()."""

    def __init__(self, path: str | Path = "contacts.sqlite3", *,
                 default_country_code: str | None = None):
        self._country = _country_code(default_country_code)
        self._db = sqlite3.connect(path, timeout=1.0)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.executescript(_SCHEMA)
        except Exception:
            self.close()
            raise

    def __enter__(self) -> ContactStore:
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self._db.close()

    def _validate(self, data: dict) -> dict:
        if not isinstance(data, dict) or not {"name", "phone"} <= data.keys():
            raise ValueError("Each contact requires a name and phone")
        if data.keys() - {"id", "name", "phone", "aliases", "tags", "slots"}:
            raise ValueError("Unknown contact field")
        return {
            "name": _text(data["name"], "Name"),
            "phone": normalize_phone(data["phone"], self._country),
            "aliases": _labels(data.get("aliases", []), "Aliases"),
            "tags": _labels(data.get("tags", []), "Tags"),
            "slots": _slots(data.get("slots", {})),
        }

    def _save(self, data: dict, contact_id: int | None = None) -> int:
        """Write a validated contact and its search terms in the caller's transaction."""
        params = (data["name"], data["phone"],
                  *(json.dumps(data[k], ensure_ascii=False) for k in ("aliases", "tags", "slots")))
        try:
            if contact_id is None:
                cursor = self._db.execute(
                    "INSERT INTO contacts(name,phone,aliases,tags,slots) VALUES(?,?,?,?,?)",
                    params,
                )
                contact_id = cursor.lastrowid
            else:
                self._db.execute(
                    "UPDATE contacts SET name=?,phone=?,aliases=?,tags=?,slots=? WHERE id=?",
                    (*params, contact_id),
                )
                self._db.execute("DELETE FROM contact_terms WHERE contact_id=?", (contact_id,))
        except sqlite3.IntegrityError as exc:
            raise DuplicatePhoneError("Phone already exists") from exc
        self._db.executemany(
            "INSERT INTO contact_terms(term,contact_id) VALUES(?,?)",
            ((term, contact_id) for term in _terms(data)),
        )
        return contact_id

    def add(self, name: str, phone: str, *, aliases=(), tags=(), slots=None) -> dict:
        data = self._validate(dict(name=name, phone=phone, aliases=aliases, tags=tags,
                                   slots={} if slots is None else slots))
        with self._db:
            return self.get(self._save(data))

    def get(self, contact_id: int) -> dict:
        _check_id(contact_id)
        row = self._db.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
        if row is None:
            raise ContactNotFound(f"Contact {contact_id} not found")
        return _contact(row)

    def update(self, contact_id: int, *, slot_updates: dict | None = None,
               remove_slots=(), add_tags=(), remove_tags=(), **changes) -> dict:
        """Replace supplied fields, then edit individual slots and tags under the same lock."""
        if "id" in changes:
            raise ValueError("Contact IDs cannot change")
        updates = {} if slot_updates is None else _slots(slot_updates)
        if not isinstance(remove_slots, (list, tuple)) or any(
            not isinstance(key, str) or not key.isidentifier() for key in remove_slots
        ):
            raise ValueError("Expected an array of slot identifiers")
        removed = set(remove_slots)
        additions = _labels(add_tags, "Tags")
        removals = {tag.casefold() for tag in _labels(remove_tags, "Tags")}
        if updates.keys() & removed or any(tag.casefold() in removals for tag in additions):
            raise ValueError("Cannot add and remove the same slot or tag")
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            data = self._validate({**self.get(contact_id), **changes})
            data["slots"] = {k: v for k, v in data["slots"].items() if k not in removed}
            data["slots"].update(updates)
            data["tags"] = _labels(
                [tag for tag in data["tags"] if tag.casefold() not in removals] + additions, "Tags"
            )
            self._save(data, contact_id)
            return self.get(contact_id)

    def delete(self, contact_id: int) -> bool:
        _check_id(contact_id)
        with self._db:
            return self._db.execute("DELETE FROM contacts WHERE id=?", (contact_id,)).rowcount == 1

    def list(self, limit: int | None = None) -> list[dict]:
        if limit is not None:
            _check_limit(limit)
        rows = self._db.execute("SELECT * FROM contacts ORDER BY id LIMIT ?",
                                (-1 if limit is None else limit,))
        return [_contact(row) for row in rows]

    def _matches(self, query: str):
        if len(query) == 4 and query.isdecimal():
            for row in self._db.execute(
                "SELECT id FROM contacts WHERE substr(phone, -4)=? ORDER BY id", (query,)
            ):
                yield row[0]

        # GLOB can use the leading term index. Escape all user pattern operators.
        pattern = re.sub(r"[?*\[]", lambda m: "[" + m.group() + "]", query) + "*"
        for row in self._db.execute(
            "SELECT contact_id FROM contact_terms WHERE term GLOB ? ORDER BY term,contact_id",
            (pattern,),
        ):
            yield row[0]

        if _CJK.search(query):
            for row in self._db.execute(
                "SELECT contact_id FROM contact_terms WHERE instr(term, ?) ORDER BY term,contact_id",
                (query,),
            ):
                yield row[0]
            return
        if len(query) < 3 or query.isdecimal():
            return
        # At least one half, separated by a gap for swaps, survives a single edit.
        # Scan only the compact terms, without decoding every contact's JSON.
        mid = len(query) // 2
        rows = self._db.execute(
            """SELECT term,contact_id FROM contact_terms
               WHERE instr(term, ?) OR instr(term, ?) ORDER BY term,contact_id""",
            (query[:mid], query[mid + 1:]),
        )
        fuzzy = {}
        for term, contact_id in rows:
            if query in term:
                yield contact_id
            elif _one_edit_prefix(query, term):
                fuzzy[contact_id] = None
        yield from fuzzy

    def search(self, query: str, limit: int = 20) -> list[dict]:
        _check_limit(limit)
        if not isinstance(query, str) or "\0" in query:
            raise ValueError("Expected a search string without NUL")
        query = _fold(query)
        if not query:
            return self.list(limit)
        with self._db:
            self._db.execute("BEGIN")
            found = {}
            for contact_id in self._matches(query):
                found[contact_id] = None
                if len(found) == limit:
                    break
            return [self.get(contact_id) for contact_id in found]

    def render(self, contact_id: int, template: str | None = None, overrides: dict | None = None,
               *, preset: str | None = None, lang: str = "en") -> str:
        return _bind(self.get(contact_id), _resolve_template(template, preset, lang), overrides)

    def import_json(self, path: str | Path, conflict: str = "skip") -> dict:
        """Apply a whole JSON backup or contact array, matching by normalized phone."""
        if conflict not in ("skip", "overwrite", "merge"):
            raise ValueError("Expected skip, overwrite or merge")
        with open(path, encoding="utf-8") as source:
            try:
                records = json.load(source)
            except RecursionError as exc:
                raise ValueError("Contacts JSON is nested too deeply") from exc
        if isinstance(records, dict):
            version = records.get("version", 1)
            if type(version) is not int or version != 1:
                raise ValueError("Unsupported contacts format version")
            records = records.get("contacts")
        if not isinstance(records, list):
            raise ValueError("Expected a contacts array")

        counts = dict(added=0, skipped=0, overwritten=0, merged=0)
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            for index, record in enumerate(records):
                try:
                    incoming = self._validate(record)
                except ValueError as exc:
                    raise ValueError(f"contacts[{index}]: {exc}") from exc
                row = self._db.execute(
                    "SELECT * FROM contacts WHERE phone=?", (incoming["phone"],)
                ).fetchone()
                if row is None:
                    self._save(incoming)
                    counts["added"] += 1
                elif conflict == "skip":
                    counts["skipped"] += 1
                elif conflict == "overwrite":
                    self._save(incoming, row["id"])
                    counts["overwritten"] += 1
                else:
                    local = _contact(row)
                    aliases = local["aliases"] + incoming["aliases"]
                    if incoming["name"].casefold() != local["name"].casefold():
                        aliases.append(incoming["name"])
                    local["aliases"] = _labels(aliases, "Aliases")
                    local["tags"] = _labels(local["tags"] + incoming["tags"], "Tags")
                    local["slots"].update(incoming["slots"])
                    self._save(local, row["id"])
                    counts["merged"] += 1
        return counts

    def export_json(self, path: str | Path) -> int:
        """Atomically replace a UTF-8 backup in the destination's own directory."""
        target = Path(path)
        database = self._db.execute("PRAGMA database_list").fetchone()["file"]
        if database and target.exists() and target.samefile(database):
            raise ValueError("Export would replace the contacts database")
        records = self.list()
        for record in records:
            del record["id"]
        temporary = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, delete=False
        )
        try:
            with temporary:
                json.dump({"version": 1, "contacts": records}, temporary,
                          ensure_ascii=False, indent=2, allow_nan=False)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary.name, target)
        except BaseException:
            Path(temporary.name).unlink(missing_ok=True)
            raise
        return len(records)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _slot_argument(raw: str) -> dict:
    # argparse otherwise echoes the full argument in conversion errors.
    try:
        return _slots(json.loads(raw))
    except (ValueError, RecursionError) as exc:
        raise argparse.ArgumentTypeError(
            "Expected a JSON object with slot identifiers and scalar values"
        ) from exc


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", default="contacts.sqlite3")
    parser.add_argument("--country-code", help="Calling code for national input")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("--name", required=True)
    add.add_argument("--phone", required=True)
    add.add_argument("--alias", action="append", default=[])
    add.add_argument("--tag", action="append", default=[])
    add.add_argument("--slots", type=_slot_argument, default="{}", metavar="JSON")

    update = commands.add_parser("update")
    update.add_argument("id", type=int)
    update.add_argument("--name")
    update.add_argument("--phone")
    update.add_argument("--slots", type=_slot_argument, metavar="JSON")
    update.add_argument("--remove-slot", action="append", default=[], metavar="KEY")
    update.add_argument("--add-tag", "--tag", action="append", default=[], metavar="TAG")
    update.add_argument("--remove-tag", action="append", default=[], metavar="TAG")

    listing = commands.add_parser("list")
    listing.add_argument("--limit", type=int)
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=20)

    presets = commands.add_parser("presets")
    render = commands.add_parser("render")
    for command in (presets, render):
        command.add_argument("--lang", choices=("en", "zh"), default="en")
    render.add_argument("id", type=int)
    render.add_argument("template", nargs="?")
    render.add_argument("--preset", metavar="ID")
    render.add_argument("--slots", type=_slot_argument, default="{}", metavar="JSON")
    load = commands.add_parser("import")
    load.add_argument("path", type=Path)
    load.add_argument("--conflict", choices=("skip", "overwrite", "merge"), default="skip")
    commands.add_parser("export").add_argument("path", type=Path)
    commands.add_parser("delete").add_argument("id", type=int)
    return parser


def _run(store: ContactStore, args: argparse.Namespace) -> dict:
    if args.command == "add":
        return {"contact": store.add(args.name, args.phone, aliases=args.alias,
                                     tags=args.tag, slots=args.slots)}
    if args.command == "update":
        fields = {k: v for k, v in (("name", args.name), ("phone", args.phone)) if v is not None}
        if not (fields or args.slots or args.remove_slot or args.add_tag or args.remove_tag):
            raise ValueError("Specify at least one contact edit")
        contact = store.update(args.id, slot_updates=args.slots, remove_slots=args.remove_slot,
                               add_tags=args.add_tag, remove_tags=args.remove_tag, **fields)
        return {"contact": contact}
    if args.command == "list":
        return {"contacts": store.list(args.limit)}
    if args.command == "search":
        return {"contacts": store.search(args.query, args.limit)}
    if args.command == "render":
        template = _resolve_template(args.template, args.preset, args.lang)
        contact = store.get(args.id)
        return {"id": args.id, "phone": contact["phone"],
                "text": _bind(contact, template, args.slots)}
    if args.command == "import":
        return store.import_json(args.path, args.conflict)
    if args.command == "export":
        return {"exported": store.export_json(args.path)}
    if args.command == "delete":
        return {"deleted": store.delete(args.id)}
    raise ValueError("Unknown command")


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        if args.command == "presets":
            result = {"lang": args.lang, "presets": list_presets(args.lang)}
        else:
            with ContactStore(args.db, default_country_code=args.country_code) as store:
                result = _run(store, args)
    except (ValueError, ContactNotFound, OSError, sqlite3.Error) as exc:
        if isinstance(exc, MissingSlotsError):
            code = "missing_slots"
        elif isinstance(exc, ContactNotFound):
            code = "not_found"
        elif isinstance(exc, DuplicatePhoneError):
            code = "duplicate_phone"
        elif isinstance(exc, (OSError, sqlite3.Error)):
            code = "storage_error"
        else:
            code = "invalid_input"
        error = {"ok": False, "error": code, "message": str(exc)}
        if isinstance(exc, MissingSlotsError):
            error["missing"] = exc.missing
        print(json.dumps(error))
        return 1
    print(json.dumps({"ok": True, **result}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
