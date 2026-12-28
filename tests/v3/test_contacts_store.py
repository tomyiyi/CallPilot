"""Regression tests using synthetic contacts, temporary files and real CLI processes."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest

from contacts_store import (
    ContactNotFound,
    ContactStore,
    DuplicatePhoneError,
    MissingSlotsError,
    list_presets,
    normalize_phone,
    render_template,
)


PHONE = "+12025550100"
OTHER = "+12025550101"
CLI = (Path(__file__).resolve().parents[2] / "engine" / "contacts_store.py").resolve()


@pytest.fixture
def store():
    with ContactStore(":memory:") as db:
        yield db


@pytest.fixture
def desk(store):
    return store.add("Café Dispatch", PHONE, aliases=["Delivery Team", "速递"],
                     tags=["courier", "Priority"], slots={"order_id": "0012", "address": "Desk A"})


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.mark.parametrize("phone,code,expected", [
    (" +1 (202) 555-0100 ", None, PHONE),
    ("00 1 202.555.0100", None, PHONE),
    ("202 555 0100", "1", PHONE),
    ("202-555-0100", "+1", PHONE),
    ("+44 20 7946 0000", "1", "+442079460000"),
    ("+123456789012345", None, "+123456789012345"),
])
def test_normalization(phone, code, expected):
    assert normalize_phone(phone, code) == expected


@pytest.mark.parametrize("value", [
    None, 12025550100, "", "2025550100", "+01234567", "+123456", "+1234567890123456",
    "++12025550100", "+1 202 555 0100 ext. 3", "+12025550100,4", "tel:+12025550100",
])
def test_reject_ambiguous_or_unsafe_phone(value):
    with pytest.raises(ValueError):
        normalize_phone(value)


def test_bad_calling_code():
    with pytest.raises(ValueError):
        ContactStore(":memory:", default_country_code="00")


def test_create_defaults(store):
    assert store.add("  Medical  ", PHONE) == {
        "id": 1, "name": "Medical", "phone": PHONE, "aliases": [], "tags": [], "slots": {}
    }


def test_labels_preserve_first_spelling_and_order(store):
    contact = store.add("Desk", PHONE, tags=[" courier ", "COURIER", "medical"],
                        aliases=[" Support", "support", "Desk 2"])
    assert contact["tags"] == ["courier", "medical"]
    assert contact["aliases"] == ["Support", "Desk 2"]


@pytest.mark.parametrize("fields", [
    {"name": "  "}, {"name": 1}, {"tags": "support"}, {"tags": [""]},
    {"aliases": [None]}, {"aliases": "word"}, {"slots": []},
    {"slots": {"bad key": "value"}}, {"slots": {"nested": {}}},
    {"slots": {"infinite": float("inf")}}, {"slots": {"list": [1]}},
])
def test_reject_invalid_contact(store, fields):
    with pytest.raises(ValueError):
        store.add(**{"name": "Desk", "phone": PHONE, **fields})
    assert store.list() == []


def test_duplicate_normalized_phone(store, desk):
    with pytest.raises(DuplicatePhoneError):
        store.add("Second", "00 1 202 555 0100")
    assert store.list() == [desk]


def test_persist_across_connections(tmp_path):
    path = tmp_path / "contacts.sqlite3"
    with ContactStore(path, default_country_code="1") as db:
        original = db.add("Test", "2025550100", tags=["medical"], slots={"counter": 0})
    with ContactStore(path) as db:
        assert db.get(original["id"]) == original
        assert db.search("med") == [original]


def test_objects_are_snapshots(store, desk):
    desk["slots"].clear()
    desk["aliases"].append("Uncommitted")
    saved = store.get(desk["id"])
    assert saved["slots"]["order_id"] == "0012"
    assert "Uncommitted" not in saved["aliases"]


def test_update_partially_replaces_fields_and_search_terms(store, desk):
    updated = store.update(desk["id"], name="Clinic", tags=["medical"], phone=OTHER)
    assert updated["aliases"] == desk["aliases"]
    assert updated["slots"] == desk["slots"]
    assert store.search("clinic") == store.search("medical") == store.search("0101") == [updated]
    assert store.search("dispatch") == store.search("courier") == store.search("0100") == []


def test_update_can_clear_collections(store, desk):
    updated = store.update(desk["id"], aliases=[], tags=[], slots={})
    assert updated == {**desk, "aliases": [], "tags": [], "slots": {}}
    assert store.search("delivery") == []


def test_update_duplicate_rolls_back(store, desk):
    store.add("Second", OTHER)
    with pytest.raises(DuplicatePhoneError):
        store.update(desk["id"], phone=OTHER, tags=["superseded"])
    assert store.search("courier") == [desk]
    assert store.search("superseded") == []


def test_update_disallows_unknown_fields_and_id(store, desk):
    with pytest.raises(ValueError):
        store.update(desk["id"], id=7)
    with pytest.raises(ValueError):
        store.update(desk["id"], tag=["medical"])
    assert store.list() == [desk]


def test_missing_contact_errors(store):
    with pytest.raises(ContactNotFound):
        store.get(9)
    with pytest.raises(ContactNotFound):
        store.update(9, name="Unknown")
    with pytest.raises(ContactNotFound):
        store.render(9, "Hello")


def test_delete_cascades_and_does_not_recycle_id(store, desk):
    assert store.delete(desk["id"]) is True
    assert store.delete(desk["id"]) is False
    assert store.search("delivery") == []
    assert store.add("New", PHONE)["id"] != desk["id"]


def test_list_and_blank_search_use_id_order(store, desk):
    other = store.add("Another", OTHER)
    assert store.list() == store.search("   ") == [desk, other]
    assert store.list(limit=1) == store.search("", limit=1) == [desk]


def test_bad_ids_and_limits_rejected(store, desk):
    for value in [0, -1, 0.5, True, 2**63]:
        with pytest.raises(ValueError):
            store.delete(value)
        with pytest.raises(ValueError):
            store.search("test", limit=value)
        with pytest.raises(ValueError):
            store.list(limit=value)
    assert store.list() == [desk]


@pytest.mark.parametrize("query", ["CAFE", "dispatch", "deli", "TEAM", "速", "COU", "prior", "0100"])
def test_search_prefix_name_word_alias_tag_and_last_four(store, desk, query):
    assert store.search(query) == [desk]


@pytest.mark.parametrize("query", ["cafee", "disptch", "delivwry", "cuorier", "xourier", "riority"])
def test_search_typo_or_substring(store, desk, query):
    assert store.search(query) == [desk]


@pytest.mark.parametrize("field", ["name", "aliases", "tags"])
@pytest.mark.parametrize("query", ["快递", "顺丰", "丰", "顺丰快递"])
def test_cjk_interior_match_in_each_label(store, field, query):
    label = "东区顺丰快递驿站"
    data = {"name": "Dispatch", "phone": PHONE, field: label if field == "name" else [label]}
    contact = store.add(**data)
    store.add("西区顺风快运站", OTHER)
    assert store.search(query) == [contact]


def test_cjk_exact_prefix_then_interior_deduplicated(store):
    interior = store.add("社区快递站", PHONE, aliases=["南门快递点"], tags=["常用快递"])
    prefix = store.add("快递员", OTHER)
    exact = store.add("服务台", "+12025550102", tags=["快递"])
    assert store.search("快递") == [exact, prefix, interior]
    assert store.search("快递", limit=2) == [exact, prefix]


def test_mixed_cjk_english_labels_keep_english_fuzzy_matching(store):
    entry = store.add("东区SF顺丰速运", PHONE, aliases=["Dispatch"], tags=["常用快递"])
    assert store.search("sf顺丰") == [entry]
    assert store.search("disptach") == [entry]
    assert store.search("顺丰速递") == []
    assert store.search("is") == []


def test_search_exact_before_prefix_before_fuzzy_and_no_duplicate_hits(store):
    fuzzy = store.add("Shup", PHONE)
    longer = store.add("Shopping", OTHER, tags=["Shopper"], aliases=["Shopfront"])
    exact = store.add("Shop", "+12025550102")
    assert store.search("shop") == [exact, longer, fuzzy]
    assert store.search("shop", limit=2) == [exact, longer]


def test_numeric_query_does_not_fuzz_or_match_phone_interior(store, desk):
    assert store.search("0101") == []
    assert store.search("2025") == []
    assert store.search("100") == []


def test_same_last_four_returns_both_in_id_order(store, desk):
    other = store.add("Other", "+12125550100")
    assert store.search("0100") == [desk, other]
    assert store.search("0100", limit=1) == [desk]


def test_search_patterns_are_literal(store, desk):
    for character in "*?[":
        assert store.search(character) == []
    assert store.search("' OR 1=1 --") == []
    assert store.list() == [desk]


def test_slots_are_not_search_terms(store, desk):
    assert store.search("0012") == []
    assert store.search("Desk A") == []


def test_render_contact_builtins_and_slots(store, desk):
    assert store.render(desk["id"], "{{ name }} {{phone}} {{tail_digits}} #{{order_id}}") == (
        "Café Dispatch +12025550100 0100 #0012"
    )


def test_per_call_values_do_not_mutate_contact_or_redirect_phone(store, desk):
    store.update(desk["id"], slots={"name": "Caller", "tail_digits": "0011"})
    template = "{{name}} / {{phone}} / {{tail_digits}}"
    assert store.render(desk["id"], template, {"name": "One call", "phone": OTHER}) == (
        "One call / +12025550100 / 0011"
    )
    assert store.render(desk["id"], template) == "Caller / +12025550100 / 0011"


SCENARIOS = {
    "courier_dropoff": {"name": "Parcel Desk", "address": "A-101"},
    "booking_reservation": {"party_size": 4, "date": "2027-06-01", "time": "18:30"},
    "support_refund": {"order_id": "00002"},
    "property_repair": {"address": "A-101", "issue": "漏水"},
}


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("preset", SCENARIOS)
def test_localized_presets_describe_and_bind_required_slots(store, lang, preset):
    entry = next(item for item in list_presets(lang) if item["id"] == preset)
    slots = SCENARIOS[preset]
    assert set(entry["required_slots"]) == set(slots)
    assert entry["title"].isascii() == (lang == "en")
    with pytest.raises(MissingSlotsError) as error:
        render_template(entry["template"], {})
    assert error.value.missing == entry["required_slots"]
    contact = store.add("Test", PHONE, slots=slots)
    rendered = store.render(contact["id"], preset=preset, lang=lang)
    assert rendered == render_template(entry["template"], slots)
    assert all(str(value) in rendered for value in slots.values())
    assert "{{" not in rendered


def test_presets_cannot_be_mutated_by_callers():
    items = list_presets()
    items[0]["title"] = "changed"
    items[0]["required_slots"].clear()
    assert list_presets()[0]["required_slots"]
    assert list_presets()[0]["title"] != "changed"


def test_update_removes_case_sensitive_keys_independently(store):
    entry = store.add("Test", PHONE, slots={"Key": "A", "key": "B", "keep": "C"})
    entry = store.update(entry["id"], remove_slots=["Key", "key"], slot_updates={"null_key": None})
    assert entry["slots"] == {"keep": "C", "null_key": None}


def test_strict_missing_slots_ordered_unique():
    with pytest.raises(MissingSlotsError) as error:
        render_template("{{b}} {{a}} {{b}} {{other|default}} {{c}}", {"a": " ", "c": None})
    assert error.value.missing == ["b", "a", "c"]


def test_preview_leaves_missing_tokens_verbatim():
    assert render_template("{{ missing }} {{x|fallback}}", {}, strict=False) == (
        "{{ missing }} fallback"
    )


def test_defaults_blank_null_zero_and_false():
    result = render_template("{{a| A }}{{b|B}}{{c|C}}{{d|D}}{{e|}}",
                             {"a": None, "b": " ", "c": 0, "d": False})
    assert result == "AB0False"


def test_values_bound_once_with_unicode_and_literal_braces():
    assert render_template("{ok} {{姓名}} {{a|b|c}}", {"姓名": "{{other}}"}) == "{ok} {{other}} b|c"


@pytest.mark.parametrize("template", ["{{}}", "{{a-b}}", "unfinished {{a", "x}}", "{{a|{{b}}}}"])
def test_invalid_template_is_never_ready_to_dial(template):
    with pytest.raises(ValueError):
        render_template(template, {"a": "A", "b": "B"})


def test_export_utf8_round_trip_assigns_local_ids(store, desk, tmp_path):
    path = tmp_path / "contacts.json"
    assert store.export_json(path) == 1
    raw = path.read_text(encoding="utf-8")
    assert "速递" in raw
    assert json.loads(raw) == {"version": 1, "contacts": [
        {k: v for k, v in desk.items() if k != "id"}
    ]}
    with ContactStore(":memory:") as copy:
        copy.add("Different", OTHER)
        assert copy.import_json(path) == dict(added=1, skipped=0, overwritten=0, merged=0)
        assert copy.search("速递") == [{**desk, "id": 2}]


def test_empty_export_replaces_existing_file(store, tmp_path):
    target = write_json(tmp_path / "backup.json", ["old"])
    assert store.export_json(target) == 0
    assert json.loads(target.read_text()) == {"version": 1, "contacts": []}
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_failed_atomic_export_preserves_old_file_and_removes_temp(
    store, desk, tmp_path, monkeypatch, operation
):
    target = write_json(tmp_path / "backup.json", ["old"])
    before = target.read_bytes()

    def fail(*args):
        if operation == "replace":
            assert Path(args[0]).parent == target.parent
            assert Path(args[1]) == target
        raise OSError("simulated disk failure")

    monkeypatch.setattr(os, operation, fail)
    with pytest.raises(OSError, match="simulated"):
        store.export_json(target)
    assert target.read_bytes() == before
    assert list(tmp_path.iterdir()) == [target]


def test_export_cannot_replace_open_database(tmp_path):
    database = tmp_path / "contacts.sqlite3"
    with ContactStore(database) as db:
        contact = db.add("Desk", PHONE)
        with pytest.raises(ValueError):
            db.export_json(database)
    with ContactStore(database) as db:
        assert db.list() == [contact]


def test_import_skip_matches_normalized_number_and_ignores_foreign_id(store, desk, tmp_path):
    path = write_json(tmp_path / "batch.json", [
        {"name": "Other desk", "phone": "00 1 202 555 0100"},
        {"name": "New", "phone": OTHER, "id": desk["id"]},
    ])
    assert store.import_json(path) == dict(added=1, skipped=1, overwritten=0, merged=0)
    assert store.get(desk["id"]) == desk
    assert store.search("New")[0]["id"] != desk["id"]


def test_import_overwrite_keeps_local_id_and_clears_omitted_fields(store, desk, tmp_path):
    path = write_json(tmp_path / "batch.json", [{"name": "New", "phone": PHONE}])
    assert store.import_json(path, "overwrite") == dict(added=0, skipped=0, overwritten=1, merged=0)
    assert store.get(desk["id"]) == dict(id=desk["id"], name="New", phone=PHONE,
                                        aliases=[], tags=[], slots={})
    assert store.search("priority") == []


def test_merge_preserves_local_name_and_combines_values_idempotently(store, desk, tmp_path):
    path = write_json(tmp_path / "batch.json", [{
        "name": "East Dispatch", "phone": PHONE, "aliases": ["delivery team", "Parcel"],
        "tags": ["COURIER", "support"], "slots": {"order_id": "5", "paid": False},
    }])
    assert store.import_json(path, conflict="merge") == dict(added=0, skipped=0, overwritten=0, merged=1)
    expected = {
        **desk, "aliases": [*desk["aliases"], "Parcel", "East Dispatch"],
        "tags": [*desk["tags"], "support"],
        "slots": {"address": "Desk A", "order_id": "5", "paid": False},
    }
    assert store.search("east") == [expected]
    store.import_json(path, conflict="merge")
    assert store.list() == [expected]


def test_import_duplicate_numbers_in_single_batch(store, tmp_path):
    path = write_json(tmp_path / "batch.json", [
        {"name": "First", "phone": PHONE}, {"name": "Second", "phone": "0012025550100"}
    ])
    assert store.import_json(path, "overwrite") == dict(added=1, skipped=0, overwritten=1, merged=0)
    assert [c["name"] for c in store.list()] == ["Second"]


def test_invalid_late_record_rolls_back_add_update_and_index(store, desk, tmp_path):
    path = write_json(tmp_path / "batch.json", [
        {"name": "Changed", "phone": PHONE}, {"name": "New", "phone": OTHER},
        {"name": "Bad", "phone": None},
    ])
    with pytest.raises(ValueError, match=r"contacts\[2\]"):
        store.import_json(path, "overwrite")
    assert store.list() == store.search("delivery") == [desk]
    assert store.search("changed") == store.search("new") == []
    assert store.add("Retry", OTHER)["phone"] == OTHER


@pytest.mark.parametrize("data", [
    None, {}, {"version": 2, "contacts": []}, {"contacts": "wrong"},
    [None], [{"phone": PHONE}], [{"name": "Test", "phone": PHONE, "tag": ["wrong"]}],
])
def test_invalid_json_structure(store, desk, tmp_path, data):
    path = write_json(tmp_path / "bad.json", data)
    with pytest.raises(ValueError):
        store.import_json(path)
    assert store.list() == [desk]


def test_bad_conflict_policy_does_not_write(store, tmp_path):
    path = write_json(tmp_path / "new.json", [{"name": "New", "phone": PHONE}])
    with pytest.raises(ValueError):
        store.import_json(path, "replace")
    assert store.list() == []


@pytest.fixture
def cli(tmp_path):
    def invoke(*args, success=True, raw=False):
        run = subprocess.run(
            [sys.executable, "-B", str(CLI), "--db", "dialer.sqlite3", *args],
            cwd=tmp_path, capture_output=True, text=True, timeout=10,
        )
        assert run.stderr == ""
        assert run.returncode == (0 if success else 1), run.stdout
        assert len(run.stdout.splitlines()) == 1
        result = json.loads(run.stdout)
        assert result["ok"] is success
        return run.stdout if raw else result
    return invoke


def test_cli_add_list_search_and_render(cli):
    contact = cli("--country-code", "1", "add", "--name", "医疗", "--phone", "2025550100",
                  "--alias", "Desk", "--tag", "medical", "--tag", "support",
                  "--slots", '{"order_id":"0007"}')["contact"]
    assert contact["tags"] == ["medical", "support"]
    assert cli("list")["contacts"] == [contact]
    selected = cli("search", "des", "--limit", "1")["contacts"][0]
    result = cli("render", str(selected["id"]), "{{name}} {{order_id}} {{address|NA}}",
                 "--slots", '{"address":"Lobby"}')
    assert result == {"ok": True, "id": contact["id"], "phone": PHONE, "text": "医疗 0007 Lobby"}
    assert cli("list")["contacts"] == [contact]


def test_cli_backup_and_delete(cli):
    contact = cli("add", "--name", "Backup", "--phone", PHONE)["contact"]
    assert cli("export", "copy.json") == {"ok": True, "exported": 1}
    assert cli("delete", str(contact["id"]))["deleted"] is True
    assert cli("delete", str(contact["id"]))["deleted"] is False
    assert cli("list")["contacts"] == []
    assert cli("import", "copy.json")["added"] == 1
    assert cli("import", "copy.json", "--conflict", "merge")["merged"] == 1
    assert cli("search", "0100")["contacts"][0]["phone"] == PHONE


def test_cli_missing_slots_disallows_partial_dial(cli):
    contact = cli("add", "--name", "Test", "--phone", PHONE)["contact"]
    error = cli("render", str(contact["id"]), "{{b}} {{a}} {{b}}", success=False)
    assert error["error"] == "missing_slots"
    assert error["missing"] == ["b", "a"]
    assert "text" not in error and "phone" not in error


def test_cli_duplicate_phone(cli):
    args = ("add", "--name", "Test", "--phone", PHONE)
    cli(*args)
    assert cli(*args, success=False)["error"] == "duplicate_phone"


def test_cli_malformed_slots_do_not_echo_contact_data(cli):
    error = cli("render", "1", "{{address}}", "--slots", '{"address":"Example Lobby"', success=False)
    assert error["error"] == "invalid_input"
    assert "Example Lobby" not in error["message"]


@pytest.mark.parametrize("raw", [b'{"contacts":[', b'\xff', b'[' * 5000 + b']' * 5000])
def test_cli_invalid_backup_returns_json_error(cli, tmp_path, raw):
    (tmp_path / "bad.json").write_bytes(raw)
    assert cli("import", "bad.json", success=False)["error"] == "invalid_input"
    assert cli("list")["contacts"] == []


@pytest.mark.parametrize("args,code", [
    (("render", "5", "hello"), "not_found"),
    (("search",), "invalid_input"),
    (("list", "--limit", "0"), "invalid_input"),
    (("import", "absent.json"), "storage_error"),
    (("delete", "not-an-id"), "invalid_input"),
    (("add", "--name", "Test", "--phone", PHONE, "--slots", "{"), "invalid_input"),
    (("add", "--name", "Test", "--phone", PHONE, "--slots", "null"), "invalid_input"),
])
def test_cli_json_error_for_bad_inputs(cli, args, code):
    error = cli(*args, success=False)
    assert error["error"] == code
    assert error["message"]


def test_cli_localized_menus_do_not_create_a_store(cli, tmp_path):
    english = cli("presets")
    chinese = cli("presets", "--lang", "zh")
    assert english == {"ok": True, "lang": "en", "presets": list_presets("en")}
    assert chinese == {"ok": True, "lang": "zh", "presets": list_presets("zh")}
    assert [item["id"] for item in english["presets"]] == list(SCENARIOS)
    assert [item["id"] for item in chinese["presets"]] == list(SCENARIOS)
    assert not (tmp_path / "dialer.sqlite3").exists()


def test_cli_choose_contact_and_render_scenario_with_one_call_overrides(cli):
    cli("add", "--name", "南门顺丰快递站", "--phone", PHONE, "--slots", '{"address":"服务台"}')
    selection = cli("search", "顺丰")["contacts"][0]
    contact_id = str(selection["id"])
    result = cli("render", "--preset", "courier_dropoff", contact_id,
                 "--lang", "zh", "--slots", '{"address":"前台","phone":"+12025550101"}')
    assert result == {"ok": True, "id": selection["id"], "phone": PHONE,
                      "text": "南门顺丰快递站，您好！请把我的快递放在前台，谢谢！"}
    again = cli("render", contact_id, "--preset", "courier_dropoff")
    assert again["text"] == "Hi 南门顺丰快递站, please leave my package at 服务台. Thank you!"


def test_cli_preset_missing_slots_then_retry(cli):
    cli("add", "--name", "Restaurant", "--phone", PHONE, "--slots", '{"party_size":4}')
    args = ("render", "1", "--preset", "booking_reservation", "--lang", "zh")
    error = cli(*args, success=False)
    assert error["error"] == "missing_slots"
    assert error["missing"] == ["date", "time"]
    assert "phone" not in error and "text" not in error
    result = cli(*args, "--slots", '{"date":"周五","time":"晚上六点"}')
    assert "周五晚上六点的4人桌" in result["text"]


@pytest.mark.parametrize("args", [
    ("render", "1"), ("render", "1", "--preset", "unknown"),
    ("render", "1", "manual", "--preset", "support_refund"),
    ("render", "1", "--preset", "support_refund", "--lang", "fr"),
    ("presets", "--lang", "unknown"),
])
def test_cli_rejects_invalid_scenario_selection(cli, args):
    assert cli(*args, success=False)["error"] == "invalid_input"


def test_cli_update_merges_adds_removes_and_reindexes(cli):
    old = cli("add", "--name", "Support", "--phone", PHONE, "--alias", "Helpdesk",
              "--tag", "Support", "--tag", "Old", "--slots",
              '{"order_id":"0002","address":"Desk","stale":1}')["contact"]
    contact_id = str(old["id"])
    result = cli("update", contact_id, "--slots", '{"order_id":"0003","paid":false}',
                 "--remove-slot", "stale", "--tag", "support", "--add-tag", "常用快递",
                 "--remove-tag", "old")
    expected = {**old, "slots": {"order_id": "0003", "address": "Desk", "paid": False},
                "tags": ["Support", "常用快递"]}
    assert result == {"ok": True, "contact": expected}
    assert cli("list")["contacts"] == [expected]
    assert cli("search", "快递")["contacts"] == [expected]
    assert cli("search", "old")["contacts"] == []
    assert "0003" in cli("render", contact_id, "--preset", "support_refund")["text"]


def test_cli_update_identity_preserves_existing_collections(cli):
    old = cli("add", "--name", "First", "--phone", PHONE, "--tag", "support",
              "--slots", '{"order_id":"002"}')["contact"]
    edited = cli("--country-code", "1", "update", str(old["id"]),
                 "--name", "Second", "--phone", "2025550101")
    assert edited["contact"] == {**old, "name": "Second", "phone": OTHER}
    assert cli("search", "0100")["contacts"] == []


@pytest.mark.parametrize("args", [
    (), ("--slots", "{}"), ("--slots", "[]"), ("--remove-slot", "bad name"),
    ("--slots", '{"a":42}', "--remove-slot", "a"),
    ("--tag", "Medical", "--remove-tag", "medical"),
])
def test_bad_cli_update_leaves_contact_intact(cli, args):
    saved = cli("add", "--name", "Sample", "--phone", PHONE)["contact"]
    assert cli("update", "1", *args, success=False)["error"] == "invalid_input"
    assert cli("list")["contacts"] == [saved]


def test_cli_update_unknown_contact(cli):
    assert cli("update", "9", "--tag", "support", success=False)["error"] == "not_found"


def test_reader_never_sees_uncommitted_writer(tmp_path):
    path = tmp_path / "shared.sqlite3"
    with ContactStore(path) as reader:
        original = reader.add("Committed", PHONE, tags=["派件快递站"])
        writer = sqlite3.connect(path)
        try:
            writer.execute("UPDATE contacts SET name='Pending'")
            writer.execute("DELETE FROM contact_terms")
            assert reader.list() == reader.search("快递") == [original]
            assert reader.render(original["id"], "{{name}}") == "Committed"
            writer.rollback()
        finally:
            writer.close()
        assert reader.search("快递") == [original]


def test_concurrent_readers_and_writers_keep_partial_changes_and_search_in_sync(tmp_path):
    path = tmp_path / "shared.sqlite3"
    with ContactStore(path) as store:
        contact_id = store.add("Test", PHONE, slots={"keep": "yes"})["id"]

    participants = Barrier(5, timeout=10)

    def worker(index):
        with ContactStore(path) as db:
            participants.wait()
            if index < 3:
                for step in range(10):
                    key = f"worker_{index}_{step}"
                    db.update(contact_id, slot_updates={key: step}, add_tags=[key])
                    if step == 0:
                        participants.wait()
            else:
                # Wait for a commit from every writer so reads cannot pass vacuously.
                participants.wait()
                for _ in range(30):
                    snapshot, = db.search("worker")
                    assert snapshot["id"] == contact_id
                    assert set(snapshot["tags"]) == set(snapshot["slots"]) - {"keep"}
                    assert len(snapshot["tags"]) >= 3

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(worker, range(5)))
    with ContactStore(path) as db:
        final = db.get(contact_id)
        expected = {f"worker_{i}_{j}": j for i in range(3) for j in range(10)}
        assert final["slots"] == {"keep": "yes", **expected}
        assert set(final["tags"]) == set(expected)
        assert db.search("worker_2_9") == [final]


@pytest.mark.skipif(shutil.which("swift") is None, reason="Swift toolchain unavailable")
def test_swift_jsondecoder_reads_cli_stdout(cli, tmp_path):
    """Decode the actual wire bytes with Foundation, including heterogeneous slots."""
    cli("add", "--name", "顺丰快递📦", "--phone", PHONE, "--alias", "Dispatch",
        "--tag", "常用快递", "--slots",
        '{"address":"前台","order_id":"0007","count":2,"cost":3.5,"paid":false,"note":null}')
    payloads = [
        cli("list", raw=True),
        cli("search", "快递", raw=True),
        cli("render", "1", "--preset", "courier_dropoff", "--lang", "zh", raw=True),
        cli("presets", "--lang", "zh", raw=True),
        cli("presets", raw=True),
        cli("render", "1", "--preset", "property_repair", success=False, raw=True),
        cli("search", "unmatched", raw=True),
    ]
    source = r"""
import Foundation

enum Slot: Decodable, Equatable {
    case string(String), integer(Int64), number(Double), bool(Bool), null

    init(from decoder: Decoder) throws {
        let value = try decoder.singleValueContainer()
        if value.decodeNil() { self = .null }
        else if let v = try? value.decode(Bool.self) { self = .bool(v) }
        else if let v = try? value.decode(Int64.self) { self = .integer(v) }
        else if let v = try? value.decode(Double.self) { self = .number(v) }
        else { self = .string(try value.decode(String.self)) }
    }
}
struct Contact: Decodable, Equatable {
    let id: Int64
    let name, phone: String
    let aliases, tags: [String]
    let slots: [String: Slot]
}
struct Contacts: Decodable {
    let ok: Bool
    let contacts: [Contact]
}
struct Render: Decodable {
    let ok: Bool
    let id: Int64
    let phone, text: String
}
struct Preset: Decodable {
    let id, title, template: String
    let requiredSlots: [String]
    enum CodingKeys: String, CodingKey {
        case id, title, template
        case requiredSlots = "required_slots"
    }
}
struct Menu: Decodable {
    let ok: Bool
    let lang: String
    let presets: [Preset]
}
struct Failure: Decodable {
    let ok: Bool
    let error, message: String
    let missing: [String]
}

let data = CommandLine.arguments.dropFirst().map { Data($0.utf8) }
let decoder = JSONDecoder()
do {
    let list = try decoder.decode(Contacts.self, from: data[0])
    let search = try decoder.decode(Contacts.self, from: data[1])
    let call = try decoder.decode(Render.self, from: data[2])
    let zh = try decoder.decode(Menu.self, from: data[3])
    let en = try decoder.decode(Menu.self, from: data[4])
    let failure = try decoder.decode(Failure.self, from: data[5])
    let empty = try decoder.decode(Contacts.self, from: data[6])
    guard list.ok, search.ok, list.contacts == search.contacts, list.contacts.count == 1,
          let item = list.contacts.first, item.name == "顺丰快递📦",
          item.aliases == ["Dispatch"], item.tags == ["常用快递"],
          item.slots == ["address": .string("前台"), "order_id": .string("0007"),
                         "count": .integer(2), "cost": .number(3.5),
                         "paid": .bool(false), "note": .null],
          call.ok, call.id == item.id, call.phone == item.phone,
          call.text == "顺丰快递📦，您好！请把我的快递放在前台，谢谢！",
          zh.ok, en.ok, zh.lang == "zh", en.lang == "en",
          zh.presets.count == 4, zh.presets.map(\.id) == en.presets.map(\.id),
          zh.presets.first?.requiredSlots == ["name", "address"],
          zh.presets.first?.title == "快递投放",
          !failure.ok, failure.error == "missing_slots", failure.missing == ["issue"],
          empty.ok, empty.contacts.isEmpty else { exit(1) }
    print("decoded")
} catch {
    print(error)
    exit(2)
}
"""
    result = subprocess.run(
        ["swift", "-module-cache-path", str(tmp_path / "swift-cache"), "-", *payloads],
        input=source, text=True, capture_output=True, cwd=tmp_path, timeout=90,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.strip() == "decoded"
