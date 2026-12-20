import json

import pytest

from conftest import AGENT, HUMAN
from pm import interchange, records
from pm.adapters import ticket_folder
from pm.errors import PMError


def test_records_roundtrip_keeps_leading_zero_ids_and_dates():
    text = '---\nid: 0042\ncreated: 2026-12-01\ndepends_on: 0016, 0017\n---\n\nBody\n'
    rec = records.parse(text)
    assert rec["id"] == "0042" and rec["created"] == "2026-12-01"
    assert records.parse(records.dump(rec)) == rec


def test_modules_loaded_and_generic_fallback(store):
    ids = set(store.registry.modules)
    assert {"software", "learning", "writing"} <= ids
    assert store.registry.get_type("nonexistent", "nope")["id"] == "generic"
    assert [s["id"] for s in store.registry.stages({"module": "software", "project_type": "autopilot"})][0] == "planning"


def test_core_has_no_discipline_vocabulary():
    """The core never names a module or a discipline (module interface section 8)."""
    import pathlib
    src = pathlib.Path(__file__).parents[1] / "src" / "pm"
    banned = ["software", "learning", "writing", "pull request", "code review", "autopilot"]
    for f in src.glob("*.py"):
        text = f.read_text().lower()
        for w in banned:
            assert w not in text, f"{f.name} mentions {w}"


def test_agent_cannot_cross_gates(store):
    store.project_new("demo", "Demo", AGENT)
    item = store.item_new("demo", "Do a thing", AGENT)
    assert item["ready"] is False
    with pytest.raises(PMError) as e:
        store.item_set(item["ref"], {"ready": True}, AGENT)
    assert e.value.code == "GATE_HUMAN_ONLY" and e.value.exit_code == 4
    with pytest.raises(PMError):
        store.item_set(item["ref"], {"status": "done"}, AGENT)
    assert store.item_set(item["ref"], {"status": "review"}, AGENT)["status"] == "review"
    done = store.item_set(item["ref"], {"ready": True, "status": "done"}, HUMAN)
    assert done["ready"] is True and done["x-pm"]["attested"] is True


def test_stage_gate_flow(store):
    store.project_new("demo", "Demo", AGENT, module="software", project_type="autopilot")
    r = store.stage_next("demo", AGENT)  # planning has a human gate
    assert r["advanced"] is False and r["gate"]["status"] == "pending"
    again = store.stage_next("demo", AGENT)
    assert again["gate"]["id"] == r["gate"]["id"]  # no duplicate gate
    with pytest.raises(PMError):
        store.gate_decide(r["gate"]["id"], True, AGENT)
    store.gate_decide(r["gate"]["id"], True, HUMAN)
    assert store.project("demo")["stage"] == "development"
    assert store.stage_next("demo", AGENT)["advanced"] is True


def test_non_software_module_uses_same_core(store):
    store.project_new("study", "Study", AGENT, module="learning", project_type="skill")
    i = store.item_new("study", "Drill scales", AGENT, kind="learning:drill")
    assert i["kind"] == "learning:drill"
    assert store.project("study")["stage"] == "scope"


def test_index_rebuilds_from_files(store):
    store.project_new("demo", "Demo", AGENT)
    store.item_new("demo", "One", AGENT)
    before = store.query("item")
    store.index_path.unlink()
    assert store.reindex() >= 2
    assert store.query("item") == before


def test_validation_rejects_bad_records(store):
    ex = interchange.example("item")
    assert interchange.validate_record(ex) == []
    assert interchange.validate_record({**ex, "status": "wat"})
    assert interchange.validate_record({**ex, "ready": None})
    assert "unknown major" in interchange.validate_record({**ex, "pm_format": "9.0"})[0]
    bad = {k: v for k, v in ex.items() if k != "ready"}
    assert interchange.validate_record(bad)


def test_ticket_import_dry_run_apply_idempotent(store, tickets):
    header, recs = ticket_folder.read(tickets)
    assert {r["type"] for r in recs} == {"project", "item"}
    pl = interchange.plan(store, recs, header)
    assert pl["counts"] == {"create": 3, "update": 0, "skip": 0, "invalid": 0}
    assert store.query("item") == []  # dry run wrote nothing
    with pytest.raises(PMError) as e:
        interchange.apply(store, pl, AGENT)
    assert e.value.code == "GATE_HUMAN_ONLY"
    interchange.apply(store, pl, HUMAN, "t1")
    items = {i["id"]: i for i in store.query("item")}
    assert items["0042"]["ready"] is False  # the ticket said ready: true; an import cannot approve
    assert items["0042"]["depends_on"] == ["brain:item/0040", "brain:item/0041"]
    assert items["0042"]["estimate"] == {"unit": "tokens", "value": 15000}
    assert items["0043"]["human-required"] is True
    assert store.project("kitchen-timer")["stage"] == "define"
    for _ in range(2):  # reruns change nothing
        pl2 = interchange.plan(store, *reversed(ticket_folder.read(tickets)))
        assert pl2["counts"]["create"] == 0 and pl2["counts"]["update"] == 0 and pl2["counts"]["skip"] == 3


def test_import_keeps_local_ready_and_rejects_unknown_project(store, tickets):
    header, recs = ticket_folder.read(tickets)
    interchange.apply(store, interchange.plan(store, recs, header), HUMAN)
    store.item_set("brain:item/0042", {"ready": True}, HUMAN)
    recs[1]["title"] = "Add dark mode (renamed upstream)"
    interchange.apply(store, interchange.plan(store, recs, header), HUMAN)
    got = store.get("brain:item/0042")
    assert got["ready"] is True and got["title"].endswith("(renamed upstream)")
    orphan = [{**interchange.example("item"), "project": "ghost"}]
    assert interchange.plan(store, orphan)["errors"]


def test_bundle_text_formats_and_export_roundtrip(store, tmp_path):
    fixture = "src/pm/samples/sample-skill.pm-bundle.jsonl"
    import pathlib
    path = pathlib.Path(__file__).parents[1] / fixture
    header, recs = interchange.read_bundle(path=str(path))
    interchange.apply(store, interchange.plan(store, recs, header), HUMAN, header["id"])
    assert len(store.query("item", project="sample-learning")) == 4
    h2, out = interchange.export_project(store, "sample-learning")
    store2_pl = interchange.plan(store, [r for r in out], h2)
    assert store2_pl["counts"]["create"] == 0 and store2_pl["counts"]["update"] == 0
    d = interchange.write_dir(h2, out, tmp_path / "exp")
    h3, recs3 = interchange.read_bundle(path=str(d))
    assert len(recs3) == len(out)
    fenced = "```pm-bundle\n" + interchange.to_jsonl(h2, out) + "```"
    assert len(interchange.read_bundle(text=fenced)[1]) == len(out)


def test_bundle_dir_rejects_path_traversal(tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    (tmp_path / "secret.md").write_text("---\ntype: item\n---\n")
    (d / "bundle.yaml").write_text("pm_format: '1.0'\nrecords: ['../secret.md']\n")
    with pytest.raises(PMError):
        interchange.read_bundle(path=str(d))


def test_storage_guard(store, monkeypatch):
    monkeypatch.setenv("PM_REQUIRE_SENTINEL", "1")
    store.guard()  # sentinel exists after init
    (store.root / ".pm-sentinel").unlink()
    with pytest.raises(PMError) as e:
        store.item_new  # noqa: B018
        store.project_new("x", "X", AGENT)
    assert e.value.exit_code == 7


def test_events_attribute_actor(store):
    store.project_new("demo", "Demo", AGENT)
    ev = store.events(5)
    assert ev[0]["actor"] == "agent-x" and ev[0]["class"] == "agent" and json.dumps(ev)
