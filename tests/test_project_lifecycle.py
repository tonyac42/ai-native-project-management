"""TICKET-0050: project lifecycle in the core, the CLI and the API (create, edit, hide, archive, trash, restore, merge).

Importer behaviour that belongs to TICKET-0049 (re-running an import and seeing "Tombstoned") is not tested here;
the tests check the rules file the importer will read (lifecycle section 6)."""

import hashlib
import json
import threading
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import AGENT, HUMAN
from pm import cli, interchange, lifecycle, rules
from pm.adapters import ticket_folder
from pm.app import app
from pm.errors import PMError
from pm.store import Store


def tree_hash(root: Path) -> str:
    """sha256 over every file's relative path and bytes, in sorted order (the check in lifecycle 7.6)."""
    h = hashlib.sha256()
    for f in sorted(p for p in Path(root).rglob("*") if p.is_file()):
        h.update(str(f.relative_to(root)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()


@pytest.fixture()
def mirrored(store, tickets):
    """A store holding the synthetic ticket folder as mirrored items in project kitchen-timer."""
    header, recs = ticket_folder.read(tickets)
    interchange.apply(store, interchange.plan(store, recs, header), HUMAN, "t1")
    return store


def codes(fn, *a, **kw) -> str:
    with pytest.raises(PMError) as e:
        fn(*a, **kw)
    return e.value.code


# ---------- slug rules ----------
def test_slug_rules_reserved_malformed_taken_and_permanent(store):
    for bad in ("new", "trash", "cleanup", "unsorted", "api", "static", "export"):
        assert codes(store.project_new, bad, "T", HUMAN) == "VALIDATION", bad
    assert codes(store.project_new, "a", "T", HUMAN) == "VALIDATION"  # too short
    assert store.project_new("x" * 60, "Long", HUMAN)["id"] == "x" * 40  # derived slugs are cut to 40
    store.project_new("demo", "Demo", HUMAN)
    assert codes(store.project_new, "demo", "Again", HUMAN) == "CONFLICT"
    assert codes(store.project_new, "ok-slug", "", HUMAN) == "VALIDATION"
    assert codes(store.project_set, "demo", {"slug": "other"}, HUMAN) == "USAGE"  # a slug is permanent
    assert codes(store.project_new, "demo2", "T", HUMAN, "learning", "nope") == "VALIDATION"
    assert codes(store.project_new, "demo3", "T", HUMAN, "ghost-module") == "VALIDATION"


def test_trashed_slug_is_reserved_until_purged(store):
    store.project_new("demo", "Demo", HUMAN)
    lifecycle.trash_project(store, "demo", HUMAN)
    with pytest.raises(PMError) as e:
        store.project_new("demo", "Demo", HUMAN)
    assert e.value.code == "CONFLICT" and e.value.message == lifecycle.TRASHED_MESSAGE
    lifecycle.trash_purge(store, "demo", HUMAN, "demo")
    assert store.project_new("demo", "Demo", HUMAN)["id"] == "demo"


def test_create_records_fields_and_event(store):
    p = store.project_new("study", "Study", HUMAN, "learning", "skill", "gated", "Intro.\n", method="narrow-wide-narrow", group="school")
    assert (p["module"], p["project_type"], p["stage"], p["autonomy"], p["group"], p["hidden"]) == \
        ("learning", "skill", "scope", "gated", "school", False)
    assert p["origin"] == {"kind": "manual"} and p["system"] is False
    assert store.events(1)[0]["action"] == "project.create"
    assert interchange.validate_record(p) == []
    assert codes(store.project_new, "study2", "T", HUMAN, method="nope") == "VALIDATION"
    assert "## 1. Purpose and mission" in lifecycle.starting_body("Hello", True) and lifecycle.starting_body() == ""


# ---------- edit ----------
def test_edit_records_local_fields_and_agent_limits(store):
    store.project_new("demo", "Demo", HUMAN)
    p = store.project_set("demo", {"title": "Renamed", "group": " home "}, HUMAN)
    assert p["title"] == "Renamed" and p["group"] == "home" and p["x-pm"]["local_fields"] == ["title", "group"]
    assert store.events(1)[0]["detail"] == ["title", "group"] and store.events(1)[0]["action"] == "project.update"
    assert store.project_set("demo", {"title": "Renamed"}, HUMAN)["updated"] == p["updated"]  # no change, no write
    assert store.project_set("demo", {"group": "ops", "body": "Spec."}, AGENT)["group"] == "ops"
    assert codes(store.project_set, "demo", {"title": "Agent title"}, AGENT) == "GATE_HUMAN_ONLY"
    assert codes(store.project_set, "demo", {"status": "done"}, AGENT) == "GATE_HUMAN_ONLY"
    assert codes(store.project_set, "demo", {"module": "learning"}, AGENT) == "GATE_HUMAN_ONLY"
    assert codes(store.project_set, "demo", {"autonomy": "gated"}, AGENT) == "GATE_HUMAN_ONLY"
    assert codes(store.project_set, "demo", {"status": "weird"}, HUMAN) == "VALIDATION"
    assert codes(store.project_set, "demo", {"hidden": "yes"}, HUMAN) == "VALIDATION"


def test_change_type_maps_stage_and_keeps_pending_gates(store):
    store.project_new("demo", "Demo", HUMAN, "software", "autopilot")
    gate = store.stage_next("demo", HUMAN)["gate"]  # pending gate at stage planning
    plan = store.project_set("demo", {"module": "learning", "project_type": "skill"}, HUMAN, dry_run=True)
    assert plan["stage"]["current"] == "planning" and plan["stage"]["new"] == "scope" and not plan["stage"]["kept"]
    assert [g["id"] for g in plan["orphan_gates"]] == [gate["id"]]
    assert store.project("demo")["module"] == "software"  # a dry run writes nothing
    p = store.project_set("demo", {"module": "learning", "project_type": "skill"}, HUMAN)
    assert (p["module"], p["stage"]) == ("learning", "scope") and {"module", "project_type", "stage"} <= set(p["x-pm"]["local_fields"])
    assert store.gates("demo", "pending")[0]["id"] == gate["id"]  # stays pending, shows its stored stage id
    back = store.project_set("demo", {"module": None, "project_type": "generic"}, HUMAN, dry_run=True)
    assert back["stage"]["new"] == "define"
    assert codes(store.project_set, "demo", {"module": "learning", "project_type": "nope"}, HUMAN) == "VALIDATION"


# ---------- hide and archive ----------
def test_hide_unhide_archive_restore_and_agent_rules(store):
    store.project_new("demo", "Demo", HUMAN)
    store.project_new("careful", "Careful", HUMAN, autonomy="advise")
    assert lifecycle.hide(store, "demo", AGENT)["hidden"] is True  # cosmetic: an agent may
    assert store.events(1)[0]["action"] == "project.hide"
    assert codes(lifecycle.hide, store, "demo", AGENT) == "CONFLICT"
    assert lifecycle.unhide(store, "demo", AGENT)["hidden"] is False
    assert codes(lifecycle.hide, store, "careful", AGENT) == "GATE_HUMAN_ONLY"  # advise: not for agents
    assert codes(lifecycle.archive, store, "careful", AGENT) == "GATE_HUMAN_ONLY"
    assert lifecycle.hide(store, "careful", HUMAN)["hidden"] is True
    assert lifecycle.archive(store, "demo", AGENT)["status"] == "archived"
    assert store.events(1)[0]["action"] == "project.archive"
    assert codes(lifecycle.archive, store, "demo", AGENT) == "CONFLICT"
    assert lifecycle.restore(store, "demo", AGENT)["status"] == "active"
    store.project_set("demo", {"status": "paused"}, HUMAN)
    lifecycle.archive(store, "demo", HUMAN)
    assert lifecycle.restore(store, "demo", HUMAN)["status"] == "paused"  # back to what it was
    assert codes(lifecycle.restore, store, "demo", HUMAN) == "CONFLICT"


def test_archive_with_pending_gate_leaves_it_pending_and_visible_in_the_quiet_line(store):
    store.project_new("demo", "Demo", HUMAN, "software", "autopilot")
    g = store.stage_next("demo", HUMAN)["gate"]
    prev = lifecycle.archive(store, "demo", HUMAN, dry_run=True)
    assert [x["id"] for x in prev["pending_gates"]] == [g["id"]] and store.project("demo")["status"] == "active"
    lifecycle.archive(store, "demo", HUMAN)
    assert store.gates("demo", "pending")[0]["id"] == g["id"]
    quiet = lifecycle.waiting_in_quiet_projects(store)
    assert quiet["count"] == 1 and quiet["projects"][0]["slug"] == "demo" and quiet["projects"][0]["gates"] == 1


def test_project_states_drive_counts_lists_and_item_queries(store):
    for s in ("alpha", "beta", "gamma", "delta"):
        store.project_new(s, s.title(), HUMAN)
        store.item_new(s, f"{s} one", HUMAN)
    lifecycle.hide(store, "beta", HUMAN)
    lifecycle.archive(store, "gamma", HUMAN)
    store.project_set("delta", {"status": "done"}, HUMAN)
    st = store.status()
    assert (st["counted_projects"], st["open_items"], st["hidden_projects"], st["projects"], st["items"]) == (1, 1, 2, 4, 4)
    ids = lambda show: [r["id"] for r in lifecycle.project_rows(store, show)]  # noqa: E731
    assert ids("active") == ["alpha"] and ids("hidden") == ["beta"] and ids("archived") == ["gamma"] and ids("finished") == ["delta"]
    assert ids("all") == ["alpha", "beta", "delta", "gamma"]
    assert [r["id"] for r in lifecycle.project_rows(store, "all", q="GAM")] == ["gamma"]
    assert {i["project"] for i in store.items()} == {"alpha", "delta"}  # hidden and archived are left out by default
    assert {i["project"] for i in store.items(include_archived=True)} == {"alpha", "beta", "gamma", "delta"}
    assert [i["project"] for i in store.items(project="gamma")] == ["gamma"]
    assert codes(lifecycle.project_rows, store, "bogus") == "USAGE"


# ---------- trash ----------
def test_trash_moves_folder_writes_tombstone_and_restore_returns_everything(store):
    store.project_new("demo", "Demo", HUMAN, "software", "autopilot")
    item = store.item_new("demo", "Keep me", HUMAN)
    store.stage_next("demo", HUMAN)
    folder = store.ws / "projects" / "demo"
    assert folder.is_dir()
    prev = lifecycle.trash_project(store, "demo", AGENT, dry_run=True)  # a preview is allowed for anyone
    assert prev["pm_owned_items"] == 1 and prev["needs_typed_slug"] and prev["pending_gates"] == 1 and store.get("pm:project/demo")
    assert codes(lifecycle.trash_project, store, "demo", AGENT, "demo") == "GATE_HUMAN_ONLY"
    assert codes(lifecycle.trash_project, store, "demo", HUMAN) == "VALIDATION"  # the slug must be typed
    assert codes(lifecycle.trash_project, store, "demo", HUMAN, "wrong") == "VALIDATION"
    e = lifecycle.trash_project(store, "demo", HUMAN, "demo")
    assert not folder.exists() and (Path(e["path"]) / "items").is_dir() and e["id"].startswith("demo--")
    assert store.get("pm:project/demo") is None and store.get(item["ref"]) is None and store.query("project") == []
    assert store.events(1)[0]["action"] == "project.trash"
    doc = yaml.safe_load((store.root / "config" / "import-rules.yaml").read_text())
    assert doc["tombstones"][0]["slug"] == "demo" and doc["tombstones"][0]["reason"] == "trashed" and doc["tombstones"][0]["at"].endswith("Z")
    assert [t["slug"] for t in lifecycle.trash_entries(store)] == ["demo"]
    assert lifecycle.trash_restore(store, "demo", HUMAN, dry_run=True)["conflicts"] == []
    assert codes(lifecycle.trash_restore, store, "demo", AGENT) == "GATE_HUMAN_ONLY"
    p = lifecycle.trash_restore(store, "demo", HUMAN)
    assert p["id"] == "demo" and store.get(item["ref"])["title"] == "Keep me" and store.gates("demo", "pending")
    assert store.events(1)[0]["action"] == "project.untrash"
    assert rules.load(store)["tombstones"] == [] and lifecycle.trash_entries(store) == []
    assert not (store.ws / "projects" / "demo" / ".trash.yaml").exists()


def test_trash_of_mirrored_only_project_needs_no_typed_slug_and_never_touches_the_source(mirrored, tickets):
    before = tree_hash(tickets)
    st = mirrored
    prev = lifecycle.trash_preview(st, "kitchen-timer")
    assert prev["items"] == 2 and prev["mirrored_items"] == 2 and prev["mirrored_sources"] == ["brain"] and not prev["needs_typed_slug"]
    assert "not changed" in prev["note"]
    lifecycle.trash_project(st, "kitchen-timer", HUMAN)
    assert st.query("item") == [] and tree_hash(tickets) == before


def test_system_project_cannot_be_trashed_archived_or_merged_away(store):
    lifecycle.ensure_unsorted(store, HUMAN)
    store.project_new("demo", "Demo", HUMAN)
    assert codes(lifecycle.trash_project, store, "unsorted", HUMAN) == "VALIDATION"
    assert codes(lifecycle.archive, store, "unsorted", HUMAN) == "VALIDATION"
    assert codes(lifecycle.merge, store, "unsorted", "demo", HUMAN) == "VALIDATION"
    assert lifecycle.hide(store, "unsorted", HUMAN)["hidden"] is True  # hiding is allowed
    assert codes(store.project_set, "unsorted", {"status": "paused"}, HUMAN) == "VALIDATION"
    assert lifecycle.project_rows(store, "all") == [r for r in lifecycle.project_rows(store, "all") if r["id"] != "unsorted"]


def test_purge_is_human_typed_slug_and_stays_inside_the_trash(store, tmp_path):
    store.project_new("demo", "Demo", HUMAN)
    e = lifecycle.trash_project(store, "demo", HUMAN)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")
    listed = lifecycle.trash_purge(store, e["id"], AGENT, dry_run=True)
    assert listed["bytes"] > 0 and any(f["path"] == "project.md" for f in listed["files"])
    assert codes(lifecycle.trash_purge, store, e["id"], AGENT, "demo") == "GATE_HUMAN_ONLY"
    assert codes(lifecycle.trash_purge, store, e["id"], HUMAN) == "VALIDATION"
    assert Path(e["path"]).exists()
    res = lifecycle.trash_purge(store, e["id"], HUMAN, "demo")
    assert not Path(e["path"]).exists() and outside.read_text() == "keep" and res["files"]
    assert store.events(1)[0]["action"] == "trash.purge" and store.events(1)[0]["detail"]["removed"]
    assert rules.load(store)["tombstones"][0]["slug"] == "demo"  # the tombstone outlives the purge
    assert codes(lifecycle.find_entry, store, "../../etc") == "NOT_FOUND"


# ---------- merge ----------
def test_merge_preview_apply_rules_manifest_and_undo(mirrored, tickets):
    st = mirrored
    st.project_new("other", "Other", HUMAN, "learning", "skill")  # different phases from the generic type
    own = st.item_new("kitchen-timer", "Local only", HUMAN, stage="define")
    before = tree_hash(tickets)
    prev = lifecycle.merge(st, "kitchen-timer", "other", AGENT, dry_run=True)
    assert prev["counts"] == {"item": 3} and prev["pinned"] == 2 and prev["alias"]["slug"] == "other" and "kitchen-timer" in prev["alias"]["keys"]
    assert [c["ref"] for c in prev["stage_cleared"]] == [own["ref"]] and st.project("kitchen-timer")
    assert codes(lifecycle.merge, st, "kitchen-timer", "other", AGENT) == "GATE_HUMAN_ONLY"
    assert codes(lifecycle.merge, st, "kitchen-timer", "kitchen-timer", HUMAN) == "VALIDATION"
    assert codes(lifecycle.merge, st, "kitchen-timer", "ghost", HUMAN) == "NOT_FOUND"
    res = lifecycle.merge(st, "kitchen-timer", "other", HUMAN)
    mid = res["merge_id"]
    assert {i["project"] for i in st.query("item")} == {"other"} and st.query("project")[0]["id"] == "other"
    brain = st.get("brain:item/0042")
    assert brain["x-pm"]["project_pinned"] is True and "project" in brain["x-pm"]["local_fields"]
    assert "stage" not in st.get(own["ref"])  # the target type has no such stage, so it is cleared
    assert (st.ws / "projects" / "other" / "items").is_dir() and any((st.ws / "projects" / "other" / "items").glob("brain-0042-*"))
    doc = yaml.safe_load((st.root / "config" / "import-rules.yaml").read_text())
    assert doc["sources"]["brain"]["aliases"]["kitchen-timer"] == "other"
    assert {t["slug"]: t.get("merged_into") for t in doc["tombstones"]} == {"kitchen-timer": "other"}
    man = yaml.safe_load((st.root / "trash" / "merges" / f"{mid}.yaml").read_text())
    assert man["from"] == "kitchen-timer" and len(man["moved"]) == 3 and {m["ref"] for m in man["moved"]} >= {own["ref"], "brain:item/0042"}
    ev = [e["action"] for e in st.events(40)]
    assert "project.merge" in ev and ev.count("item.move") == 3
    entry = lifecycle.trash_entries(st)[0]
    assert entry["reason"] == "merge" and entry["merged_into"] == "other" and entry["merge_id"] == mid
    assert codes(lifecycle.trash_restore, st, entry["id"], HUMAN) == "CONFLICT"  # merge entries are undone, not restored
    assert codes(lifecycle.merge_undo, st, mid, AGENT) == "GATE_HUMAN_ONLY"
    assert lifecycle.merge_undo(st, mid, HUMAN, dry_run=True)["changed"] == []
    out = lifecycle.merge_undo(st, mid, HUMAN)
    assert out["project"] == "kitchen-timer" and len(out["restorable"]) == 3
    assert {i["project"] for i in st.query("item")} == {"kitchen-timer"}
    assert st.get(own["ref"])["stage"] == "define"
    back = st.get("brain:item/0042")
    assert "project_pinned" not in back.get("x-pm", {}) and "local_fields" not in back.get("x-pm", {})
    doc = rules.load(st)
    assert doc["tombstones"] == [] and not doc["sources"]["brain"]["aliases"]
    assert codes(lifecycle.merge_undo, st, mid, HUMAN) == "CONFLICT" and tree_hash(tickets) == before
    assert st.events(1)[0]["action"] == "project.unmerge"


def test_merge_undo_refuses_when_a_moved_record_changed_unless_forced(mirrored):
    st = mirrored
    st.project_new("other", "Other", HUMAN)
    mid = lifecycle.merge(st, "kitchen-timer", "other", HUMAN)["merge_id"]
    st.item_set("brain:item/0042", {"due": "2027-01-01"}, HUMAN)  # edited after the merge (a local-owned field)
    with pytest.raises(PMError) as e:
        lifecycle.merge_undo(st, mid, HUMAN)
    assert e.value.code == "CONFLICT" and e.value.details["changed"] == ["brain:item/0042"]
    assert {i["project"] for i in st.query("item")} == {"other"} and lifecycle.trash_entries(st)
    out = lifecycle.merge_undo(st, mid, HUMAN, force=True)
    assert out["changed"] == ["brain:item/0042"]
    assert st.get("brain:item/0042")["project"] == "other" and st.get("brain:item/0043")["project"] == "kitchen-timer"


def test_merge_into_unsorted_creates_it_lazily_and_manifest_ids_are_checked(store):
    store.project_new("one", "One", HUMAN)
    store.item_new("one", "x", HUMAN)
    assert store.get("pm:project/unsorted") is None
    lifecycle.merge(store, "one", "unsorted", HUMAN)
    assert store.get("pm:project/unsorted")["system"] is True and store.query("item")[0]["project"] == "unsorted"
    assert lifecycle.unsorted_items(store)
    assert codes(lifecycle.load_manifest, store, "../../x") == "NOT_FOUND"
    assert codes(lifecycle.merge, store, "unsorted", "one", HUMAN) in ("VALIDATION", "NOT_FOUND")


def test_item_move_pins_mirrored_items_and_records_alias_when_remembered(mirrored):
    st = mirrored
    st.project_new("elsewhere", "Elsewhere", HUMAN)
    raw = st.get("brain:item/0042")
    raw["x-brain"] = {**raw.get("x-brain", {}), "project_raw": "kitchen timer (old)"}
    st.save(raw, HUMAN, "item.update")
    assert codes(st.item_set, "brain:item/0042", {"project": "elsewhere"}, AGENT) == "GATE_HUMAN_ONLY"
    assert codes(st.item_set, "brain:item/0042", {"project": "ghost"}, HUMAN) == "NOT_FOUND"
    lifecycle.move_item(st, "brain:item/0042", "elsewhere", HUMAN, remember=True)
    moved = st.get("brain:item/0042")
    assert moved["project"] == "elsewhere" and moved["x-pm"]["project_pinned"] is True and "project" in moved["x-pm"]["local_fields"]
    assert st.events(2)[0]["action"] == "item.move" or st.events(3)[1]["action"] == "item.move"
    assert rules.load(st)["sources"]["brain"]["aliases"] == {"kitchen timer (old)": "elsewhere"}
    own = st.item_new("elsewhere", "mine", AGENT)
    st.project_new("third", "Third", HUMAN)
    assert st.item_set(own["ref"], {"project": "third"}, AGENT)["project"] == "third"  # an agent may move its own items


def test_moving_to_unsorted_creates_it_lazily(mirrored):
    st = mirrored
    assert st.get("pm:project/unsorted") is None
    st.item_set("brain:item/0043", {"project": "unsorted"}, HUMAN)
    assert st.get("pm:project/unsorted") and [i["ref"] for i in lifecycle.unsorted_items(st)] == ["brain:item/0043"]


def test_bulk_reports_done_and_skipped_with_reasons(store):
    for s in ("aa", "bb"):
        store.project_new(s, s.upper(), HUMAN)
    store.item_new("bb", "own", HUMAN)
    r = lifecycle.bulk(store, "hide", ["aa", "bb", "ghost", "aa"], HUMAN)
    assert r["done"] == ["aa", "bb"] and r["skipped"][0]["slug"] == "ghost" and r["skipped"][0]["reason"]
    assert [e["action"] for e in store.events(3)].count("project.hide") == 2  # one event per project
    r = lifecycle.bulk(store, "trash", ["aa", "bb"], HUMAN)
    assert r["done"] == ["aa"] and r["skipped"][0]["slug"] == "bb" and "Type the slug" in r["skipped"][0]["reason"]
    r = lifecycle.bulk(store, "trash", ["bb"], HUMAN, confirms={"bb": "bb"})
    assert r["done"] == ["bb"]
    assert codes(lifecycle.bulk, store, "purge", ["aa"], HUMAN) == "USAGE"


# ---------- import rules file ----------
def test_rules_file_format_matches_the_spec_and_survives_hand_edits(store):
    store.project_new("demo", "Demo", HUMAN)
    lifecycle.trash_project(store, "demo", HUMAN)
    doc = yaml.safe_load(rules.rules_path(store).read_text())
    assert doc["rules_format"] == 1 and set(doc) >= {"sources", "projects", "tombstones"}
    doc["projects"] = {"keep-me": {"title": "Kept"}}
    rules.rules_path(store).write_text(yaml.safe_dump(doc))
    store.project_new("demo2", "Demo 2", HUMAN)
    lifecycle.trash_project(store, "demo2", HUMAN)
    assert rules.load(store)["projects"] == {"keep-me": {"title": "Kept"}}  # unrelated keys are preserved
    assert [t["slug"] for t in rules.tombstones(store)] == ["demo", "demo2"]
    rules.rules_path(store).write_text("tombstones: [oops\n")
    store.project_new("demo3", "Demo 3", HUMAN)
    store.item_new("demo3", "x", HUMAN)
    with pytest.raises(PMError) as e:
        lifecycle.trash_project(store, "demo3", HUMAN, "demo3")
    assert e.value.code == "VALIDATION" and store.get("pm:project/demo3")  # nothing moved when the rules file is invalid
    assert rules.rules_path(store).read_text() == "tombstones: [oops\n"  # and the broken file was not overwritten
    assert rules.normalise_raw('  "Homeserver /   Backups" ') == "Homeserver / Backups"


# ---------- locking (BUG-12) ----------
def test_parallel_writers_do_not_lose_updates(store):
    store.project_new("demo", "Demo", HUMAN)
    ref = store.item_new("demo", "Shared", HUMAN)["ref"]
    n = 16
    errors: list[Exception] = []

    def worker(i: int) -> None:
        try:
            s = Store(store.root)  # an independent writer, as a separate process would be
            s.item_log(ref, f"line {i}", HUMAN)
            s.project_set("demo", {"group": f"g{i}"}, HUMAN)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    body = store.get(ref)["body"]
    assert sum(1 for i in range(n) if f": line {i}\n" in body + "\n") == n, body
    assert store.project("demo")["group"].startswith("g")
    assert len([e for e in Store(store.root).events(500) if e["action"] == "item.log"]) == n


def test_lock_is_reentrant_within_one_thread(store):
    with store.lock():
        with store.lock():
            store.next_id("x")
        store.project_new("inner", "Inner", HUMAN)
    assert store.project("inner")


# ---------- CLI ----------
def run(capsys, *argv):
    rc = cli.main([*argv, "--json"])
    out = capsys.readouterr()
    return rc, (json.loads(out.out) if out.out.strip() else json.loads(out.err or "{}"))


def test_cli_project_lifecycle_commands(store, capsys):
    assert run(capsys, "project", "new", "demo", "--title", "Demo", "--group", "ops", "--module", "learning", "--type", "skill")[0] == 0
    assert run(capsys, "project", "hide", "demo")[1]["data"]["hidden"] is True
    assert run(capsys, "project", "list", "--show", "hidden")[1]["data"][0]["id"] == "demo"
    assert run(capsys, "project", "list", "--show", "active")[1]["data"] == []
    assert run(capsys, "project", "unhide", "demo")[0] == 0
    rc, out = run(capsys, "project", "set", "demo", "module=software", "project_type=autopilot", "--dry-run")
    assert rc == 0 and out["data"]["stage"]["new"] == "planning"  # a preview is open to agents
    assert run(capsys, "project", "set", "demo", "module=software", "project_type=autopilot")[0] == 4  # applying is not
    assert run(capsys, "project", "set", "demo", "title=Demo two", "--as-human", "--yes")[0] == 0
    assert run(capsys, "project", "archive", "demo", "--dry-run")[1]["data"]["slug"] == "demo"
    assert run(capsys, "project", "archive", "demo")[0] == 0
    assert run(capsys, "project", "restore", "demo")[0] == 0
    assert run(capsys, "project", "log", "demo", "A note")[0] == 0 and "A note" in store.project("demo")["body"]
    assert run(capsys, "project", "trash", "demo")[0] == 4
    assert run(capsys, "project", "trash", "demo", "--dry-run")[1]["data"]["needs_typed_slug"] is False
    assert run(capsys, "project", "trash", "demo", "--as-human", "--yes")[0] == 0
    assert run(capsys, "trash", "list")[1]["data"][0]["slug"] == "demo"
    assert run(capsys, "trash", "restore", "demo")[0] == 4
    assert run(capsys, "trash", "restore", "demo", "--as-human", "--yes")[0] == 0
    assert run(capsys, "project", "trash", "demo", "--as-human", "--yes")[0] == 0
    eid = run(capsys, "trash", "list")[1]["data"][0]["id"]
    assert run(capsys, "trash", "purge", eid)[0] == 4
    assert run(capsys, "trash", "purge", eid, "--as-human", "--yes")[0] == 3  # needs --confirm
    assert run(capsys, "trash", "purge", eid, "--as-human", "--yes", "--confirm", "demo")[0] == 0
    assert run(capsys, "trash", "list")[1]["data"] == []


def test_cli_merge_and_undo(store, capsys):
    store.project_new("one", "One", HUMAN)
    store.project_new("two", "Two", HUMAN)
    store.item_new("one", "x", HUMAN)
    assert run(capsys, "project", "merge", "one", "two", "--dry-run")[1]["data"]["total"] == 1
    assert run(capsys, "project", "merge", "one", "two")[0] == 4
    assert run(capsys, "project", "merge")[0] == 2
    rc, out = run(capsys, "project", "merge", "one", "two", "--as-human", "--yes")
    assert rc == 0
    mid = out["data"]["merge_id"]
    assert run(capsys, "project", "merge", "--undo", mid, "--as-human", "--yes")[0] == 0
    assert store.query("item")[0]["project"] == "one"


def test_reference_page_lists_new_commands_and_routes_but_no_purge_route(store):
    c = TestClient(app)
    page = c.get("/reference").text
    for cmd in ("pm project hide", "pm project merge", "pm project archive", "pm trash purge", "pm trash list", "pm project log"):
        assert cmd in page, cmd
    assert not [p for p in app.openapi()["paths"] if "purge" in p], "purge must not be exposed over HTTP"
    assert "/api/v1/projects/{slug}/hide" in page and "/api/v1/projects/{slug}/merge" in page


# ---------- API ----------
def test_api_lifecycle_routes_and_gates(store):
    c = TestClient(app)
    h = {"x-pm-actor": "bot"}
    assert c.post("/api/v1/projects", json={"slug": "demo", "title": "Demo", "group": "ops", "outline": True, "body": "Hi"}, headers=h).json()["data"]["group"] == "ops"
    assert "## 1. Purpose and mission" in c.get("/api/v1/projects/demo").json()["data"]["body"]
    assert c.post("/api/v1/projects", json={"slug": "new", "title": "X"}).status_code == 422
    assert c.post("/api/v1/projects/demo/hide", headers=h).json()["data"]["hidden"] is True
    assert c.post("/api/v1/projects/demo/hide").status_code == 409
    assert [p["id"] for p in c.get("/api/v1/projects?show=hidden").json()["data"]] == ["demo"]
    assert c.post("/api/v1/projects/demo/unhide").status_code == 200
    assert c.post("/api/v1/projects/demo/archive", json={"dry_run": True}).json()["data"]["slug"] == "demo"
    assert c.post("/api/v1/projects/demo/archive").json()["data"]["status"] == "archived"
    assert c.post("/api/v1/projects/demo/restore").json()["data"]["status"] == "active"
    assert c.patch("/api/v1/projects/demo?dry_run=true", json={"title": "New title"}).json()["data"]["changed"] == ["title"]
    assert c.patch("/api/v1/projects/demo", json={"title": "New title"}).status_code == 403
    assert c.post("/api/v1/projects/demo/log", json={"text": "hello"}, headers=h).json()["data"]["body"].count("bot: hello") == 1
    assert c.post("/api/v1/projects/demo/trash").status_code == 403  # humans only
    assert c.post("/api/v1/projects/demo/trash", json={"dry_run": True}).json()["data"]["items"] == 0
    assert c.post("/api/v1/projects/demo/merge", json={"into": "demo"}).status_code == 422  # preview rules run first: same project
    assert c.post("/api/v1/projects/demo/merge", json={}).status_code == 400
    assert c.post("/api/v1/trash/demo/restore").status_code == 404
    assert c.get("/api/v1/trash").json()["data"] == []
    for purge in ("/api/v1/trash/x/purge", "/api/v1/trash/x"):
        assert c.post(purge).status_code in (404, 405) and c.delete(purge).status_code in (404, 405)
    assert c.get("/api/v1/items?project=demo").status_code == 200


def test_every_operation_has_an_event_and_source_folder_stays_byte_identical(mirrored, tickets):
    st = mirrored
    before = tree_hash(tickets)
    st.project_new("other", "Other", HUMAN)
    lifecycle.hide(st, "kitchen-timer", HUMAN)
    lifecycle.unhide(st, "kitchen-timer", HUMAN)
    lifecycle.archive(st, "kitchen-timer", HUMAN)
    lifecycle.restore(st, "kitchen-timer", HUMAN)
    st.project_set("kitchen-timer", {"title": "Timer"}, HUMAN)
    mid = lifecycle.merge(st, "kitchen-timer", "other", HUMAN)["merge_id"]
    lifecycle.merge_undo(st, mid, HUMAN)
    lifecycle.trash_project(st, "kitchen-timer", HUMAN)
    lifecycle.trash_restore(st, "kitchen-timer", HUMAN)
    lifecycle.trash_project(st, "kitchen-timer", HUMAN)
    lifecycle.trash_purge(st, "kitchen-timer", HUMAN, "kitchen-timer")
    actions = {e["action"] for e in st.events(500)}
    assert {"project.hide", "project.unhide", "project.archive", "project.restore", "project.update", "project.merge",
            "project.unmerge", "project.trash", "project.untrash", "trash.purge", "item.move"} <= actions
    assert tree_hash(tickets) == before
