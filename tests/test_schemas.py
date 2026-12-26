"""TICKET-0033: the JSON Schemas, their positive and negative conformance fixtures, and the version rules (format 1.1)."""

import copy
import json
import random
from pathlib import Path

import jsonschema
import pytest

from conftest import AGENT
from pm import FORMAT_VERSION, interchange
from pm.interchange import MAX_BODY, schema, schema_names, validate_record

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "fixtures" / "conformance"
RECORD_TYPES = [t for t in interchange.TYPES if t != "bundle"]


def load(kind: str) -> list[tuple[str, dict]]:
    return [(p.stem, json.loads(p.read_text())) for p in sorted((FIX / kind).glob("*.json"))]


def errors(case: dict) -> list[str]:
    """The errors the app finds in a fixture: the whole validator for record types and bundle headers, the bare schema otherwise."""
    if case["schema"] == "envelope":
        return [e.message for e in jsonschema.Draft202012Validator(schema("envelope")).iter_errors(case["record"])]
    return validate_record(case["record"])


# ---------- the schemas themselves ----------
@pytest.mark.parametrize("name", schema_names())
def test_every_schema_is_a_valid_2020_12_schema_with_a_reserved_id(name):
    s = schema(name)
    jsonschema.Draft202012Validator.check_schema(s)
    assert s["$schema"].endswith("2020-12/schema") and ".invalid/" in s["$id"]


def test_there_is_a_schema_for_every_record_type_and_the_bundle_and_envelope():
    assert set(RECORD_TYPES) | {"bundle", "envelope"} <= set(schema_names())


# ---------- conformance fixtures ----------
@pytest.mark.parametrize("name,case", load("valid"), ids=[n for n, _ in load("valid")])
def test_positive_fixture_is_accepted(name, case):
    assert errors(case) == [], name


@pytest.mark.parametrize("name,case", load("invalid"), ids=[n for n, _ in load("invalid")])
def test_negative_fixture_is_rejected_and_says_why(name, case):
    assert case["why"].strip()
    assert errors(case), f"{name} was accepted: {case['why']}"


@pytest.mark.parametrize("rtype", RECORD_TYPES + ["bundle"])
def test_every_type_has_positive_and_negative_fixtures(rtype):
    assert [n for n, c in load("valid") if c["schema"] == rtype], rtype
    assert [n for n, c in load("invalid") if c["schema"] == rtype], rtype


def test_the_1_1_additions_each_have_a_positive_and_a_negative_fixture():
    valid = {n for n, _ in load("valid")}
    invalid = {n for n, _ in load("invalid")}
    assert {"project-1-1", "item-x-extensions-1-1"} <= valid
    for needle in ("hidden", "system", "origin", "group", "local-fields", "project-pinned", "project-raw", "x-source-ready"):
        assert any(needle in n for n in invalid), needle
    stored = json.dumps([c["record"] for _, c in load("valid")])
    for field in ("hidden", "group", "system", "origin", "local_fields", "project_pinned", "project_raw", '"ready"'):
        assert field in stored, field


def test_fixtures_are_fictional_and_use_reserved_names():
    text = "\n".join(p.read_text() for p in FIX.rglob("*.json"))
    for word in ("http://", "https://"):
        assert word not in text


def test_unknown_major_is_rejected_and_other_minors_are_accepted():
    rec = copy.deepcopy(dict(load("valid")[0][1]["record"]))
    for ok in ("1.0", "1.1", "1.7"):
        assert validate_record({**rec, "pm_format": ok}) == []
    for bad in ("2.0", "0.9", "x", ""):
        assert validate_record({**rec, "pm_format": bad}), bad


def test_body_larger_than_the_limit_is_refused():
    rec = dict(dict(load("valid"))["item-minimal"]["record"])
    assert validate_record({**rec, "body": "x" * MAX_BODY}) == []
    assert any("body" in e for e in validate_record({**rec, "body": "x" * (MAX_BODY + 1)}))


# ---------- 1.0 readers keep working ----------
def reader_1_0(name: str) -> dict:
    """The schema as a 1.0 reader had it: without the properties and extension rules added in 1.1."""
    s = copy.deepcopy(schema(name))
    if name == "project":
        for k in ("hidden", "group", "system", "origin"):
            s["properties"].pop(k)
    if name == "envelope":
        s["patternProperties"] = {"^x-[a-z][a-z0-9-]*$": {"type": "object"}}
    return s


def test_a_1_0_reader_accepts_a_1_1_record_under_the_unknown_field_rule():
    for fixture, kind in (("project-1-1", "project"), ("item-x-extensions-1-1", "item")):
        rec = dict(load("valid"))[fixture]["record"]
        assert rec["pm_format"] == "1.1"
        for name in ("envelope", kind):
            assert list(jsonschema.Draft202012Validator(reader_1_0(name)).iter_errors(rec)) == [], (fixture, name)
    # and what a 1.0 reader does not know is the very thing 1.1 added
    proj = dict(load("valid"))["project-1-1"]["record"]
    assert set(proj) & {"hidden", "group", "system", "origin"} == {"hidden", "group", "system", "origin"}


def test_unknown_fields_are_preserved_through_the_store(store):
    store.project_new("kitchen-timer", "Kitchen timer", AGENT)
    rec = copy.deepcopy(dict(load("valid"))["item-unknown-fields"]["record"])
    rec["pm_format"] = "1.0"
    store.save(rec, AGENT, "import.create")
    stored = store.get(rec["ref"] if "ref" in rec else "example-agent:item/0003")
    assert stored["future_field"] == {"a": [1, 2]} and stored["x-vendor"] == {"anything": True}
    store.reindex()
    assert store.get(stored["ref"])["future_field"] == {"a": [1, 2]}


# ---------- fuzz: random damage never crashes the validator and never lets a bad record through ----------
JUNK = [None, True, 0, -1, 1.5, "", "x" * 50, [], [1, "a"], {}, {"k": [None]}, "../../etc/x", "‮\u0000", 10 ** 30]


def test_random_mutations_never_crash_the_validator():
    rng = random.Random(20261225)
    pool = [c["record"] for _, c in load("valid") if c["schema"] != "envelope"]
    accepted = 0
    for _ in range(600):
        rec = copy.deepcopy(rng.choice(pool))
        for _ in range(rng.randint(1, 3)):
            op = rng.choice(["drop", "junk", "add"])
            keys = list(rec)
            if op == "drop" and keys:
                rec.pop(rng.choice(keys))
            elif op == "junk" and keys:
                rec[rng.choice(keys)] = rng.choice(JUNK)
            else:
                rec[rng.choice(["x-fuzz", "zzz", "a.b", "k\nl", "é"])] = rng.choice(JUNK)
        errs = validate_record(rec)  # must return a list, whatever the damage
        assert isinstance(errs, list)
        if not errs:
            accepted += 1
            assert str(rec.get("pm_format", "")).split(".")[0] == "1"
            assert rec.get("type") in interchange.TYPES
    assert 0 < accepted < 600
