"""TICKET-0049: import rules, messy names, placeholders, skipped files, staged plans and the ten checks of lifecycle 7.6.
All tickets here are fictional and live in temporary folders."""

import json
import os
import stat
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import AGENT, HUMAN, import_folder, make_ticket, tree_hash
from pm import api, cli, importing, interchange, lifecycle, rules, sample
from pm.app import app
from pm.errors import PMError


@pytest.fixture()
def src(tmp_path):
    """A ticket folder with one ticket for each kind of raw project string."""
    root = tmp_path / "src-tickets"
    make_ticket(root, "backlog", "0001", "Plain one", "kitchen-timer")
    make_ticket(root, "backlog", "0002", "Placeholder one", "unknown")
    make_ticket(root, "needs-input", "0003", "Messy one", "homeserver / backups")
    make_ticket(root, "done", "0004", "Parenthesis one", "new repo (career-eval)")
    return root


def plan_rows(pl) -> dict:
    return {r["key"]: r for r in pl["projects_found"]}


def projects(store) -> set[str]:
    return {p["id"] for p in store.query("project")}


# ---------- 7.6 check 1: placeholders go to unsorted ----------
def test_check1_a_placeholder_project_name_goes_to_unsorted_and_no_unknown_project_exists(store, src):
    import_folder(store, src, allow_new=True)
    assert store.get("brain:item/0002")["project"] == "unsorted"
    assert "unknown" not in projects(store)
    assert store.get("brain:item/0002")["x-brain"]["project_raw"] == "unknown"  # the raw value stays visible
    assert store.get("pm:project/unsorted")["system"] is True


def test_unsorted_is_created_lazily_and_never_empty(store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0001", "Only plain", "kitchen-timer")
    import_folder(store, root, allow_new=True)
    assert "unsorted" not in projects(store)  # nothing needed it, so it was not created
    make_ticket(root, "backlog", "0002", "Needs sorting", "tbd")
    import_folder(store, root, allow_new=True)
    assert store.get("brain:item/0002")["project"] == "unsorted" and len(store.query("item", project="unsorted")) == 1


def test_a_placeholder_uses_the_rules_list_case_insensitively_and_an_empty_value_counts(store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0001", "No project at all", None)
    make_ticket(root, "backlog", "0002", "Shouting", "UNASSIGNED")
    make_ticket(root, "backlog", "0003", "Custom placeholder", "later")
    pl = importing.build_ticket_plan(store, root)
    rows = plan_rows(pl)
    assert rows[""]["status"] == "placeholder" and rows["UNASSIGNED"]["status"] == "placeholder"
    assert rows["later"]["status"] == "new"
    doc = rules.load(store)
    doc["sources"]["brain"] = {"placeholders": ["later"]}
    rules.save(store, doc)
    assert plan_rows(importing.build_ticket_plan(store, root))["later"]["status"] == "placeholder"


# ---------- 7.6 check 2: messy names ----------
def test_check2_messy_name_goes_to_unsorted_unattended_and_creates_no_project(store, src):
    pl = importing.build_ticket_plan(store, src)
    row = plan_rows(pl)["homeserver / backups"]
    assert row["status"] == "messy" and row["final"] == "unsorted"
    assert any("homeserver / backups" in w for w in pl["warnings"])
    interchange.apply(store, pl, HUMAN, "t")
    assert "homeserver-backups" not in projects(store) and store.get("brain:item/0003")["project"] == "unsorted"


def test_check2_interactive_import_proposes_candidates_and_blocks_apply(store, src):
    pl = importing.build_ticket_plan(store, src, interactive=True)
    row = plan_rows(pl)["homeserver / backups"]
    assert [(c["slug"], c["group"]) for c in row["candidates"]] == [("backups", "homeserver"), ("homeserver-backups", None)]
    paren = plan_rows(pl)["new repo (career-eval)"]
    assert paren["candidates"][0]["slug"] == "career-eval"
    assert row["needs_choice"] and pl["blocking"]
    with pytest.raises(PMError) as e:
        interchange.apply(store, pl, HUMAN, "t")
    assert e.value.code == "VALIDATION" and not store.query("item")


def test_unattended_creates_plain_projects_only_with_the_flag(store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0001", "Plain", "kitchen-timer")
    pl = importing.build_ticket_plan(store, root)
    assert pl["counts"]["create"] == 2 and any("--allow-new-projects" in w for w in pl["warnings"])  # the item and Unsorted
    assert [o["ref"] for o in pl["operations"] if o["type"] == "project"] == ["pm:project/unsorted"]
    pl = importing.build_ticket_plan(store, root, allow_new=True)
    assert [o["ref"] for o in pl["operations"] if o["type"] == "project"] == ["pm:project/kitchen-timer"]


# ---------- 7.6 check 3 and 4: skipped files, folder beats front matter ----------
def test_check3_templates_unrendered_and_non_status_folders_are_skipped_with_reasons(store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0001", "Real", "kitchen-timer")
    (root / "TEMPLATE.md").write_text("---\nid: 0000\ntitle: t\n---\n")
    (root / "backlog" / "TEMPLATE-ticket.md").write_text("---\nid: 0000\ntitle: t\n---\n")
    make_ticket(root, "backlog", "{{ID}}", "Unrendered id", "kitchen-timer")
    make_ticket(root, "backlog", "0006", "{{TITLE}}", "kitchen-timer")
    make_ticket(root, "backlog", "0007", "Braces in project", "{{PROJECT}}")
    make_ticket(root, "backlog", "abc", "Not numeric", "kitchen-timer")
    make_ticket(root, "notes", "0008", "In a notes folder", "kitchen-timer")
    (root / "backlog" / "no-front-matter.md").write_text("Just text.\n")
    (root / "README.md").write_text("# Readme\n")
    pl = importing.build_ticket_plan(store, root, allow_new=True)
    got = {x["file"]: x["reason"] for x in pl["skipped_files"]}
    assert "skip pattern" in got["TEMPLATE.md"] and "skip pattern" in got["backlog/TEMPLATE-ticket.md"] and "skip pattern" in got["README.md"]
    assert any("{{ }}" in r for f, r in got.items() if "unrendered-id" in f or "unrendered" in f)
    assert any("{{ }}" in r for f, r in got.items() if "braces-in-project" in f)
    assert any("not 1 to 6 digits" in r for r in got.values())
    assert any("status folder" in r for f, r in got.items() if f.startswith("notes/"))
    assert any("no id or no title" in r for f, r in got.items() if "no-front-matter" in f)
    assert [o["ref"] for o in pl["operations"] if o["type"] == "item"] == ["brain:item/0001"]
    assert len(pl["skipped_files"]) == 9
    assert "Skipped 9 file(s):" in cli._import_text(pl, False)


def test_check4_the_folder_name_beats_a_disagreeing_front_matter_status_with_a_warning(store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0005", "Mismatch", "kitchen-timer", status="done")
    pl = importing.build_ticket_plan(store, root, allow_new=True)
    interchange.apply(store, pl, HUMAN, "t")
    assert store.get("brain:item/0005")["status"] == "backlog"
    assert any("front matter says done, the folder says backlog" in w for w in pl["warnings"])


# ---------- 7.6 check 5: collisions ----------
def test_check5_two_names_that_slugify_alike_warn_and_block_apply_until_resolved(store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0001", "Upper", "Mac Archives")
    make_ticket(root, "backlog", "0002", "Lower", "Mac archives")
    pl = importing.build_ticket_plan(store, root, allow_new=True)
    assert any("'Mac Archives' and 'Mac archives' both map to mac-archives" in w for w in pl["warnings"])
    assert pl["blocking"] and all(r["needs_choice"] for r in pl["projects_found"])
    with pytest.raises(PMError):
        interchange.apply(store, pl, HUMAN, "t")
    # one explicit choice resolves it: the other row is then the only default
    choices = {"Mac Archives": {"action": "create", "slug": "mac-archives", "title": "Mac Archives"}}
    pl = importing.build_ticket_plan(store, root, allow_new=True, choices=choices)
    assert not pl["blocking"]
    interchange.apply(store, pl, HUMAN, "t")
    assert store.get("brain:item/0001")["project"] == store.get("brain:item/0002")["project"] == "mac-archives"


def test_collision_also_blocks_unattended_imports(store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0001", "A", "Homeserver")
    make_ticket(root, "backlog", "0002", "B", "homeserver")
    store.project_new("homeserver", "Homeserver", HUMAN)
    pl = importing.build_ticket_plan(store, root)
    assert pl["blocking"] and all(r["status"] == "existing" for r in pl["projects_found"])


# ---------- 7.6 check 6: trash, re-run, it does not return ----------
def test_check6_a_trashed_project_is_tombstoned_on_the_next_dry_run_and_does_not_return(store, src):
    import_folder(store, src, allow_new=True)
    lifecycle.trash_project(store, "kitchen-timer", HUMAN)
    pl = importing.build_ticket_plan(store, src, allow_new=True)
    assert [t["slug"] for t in pl["tombstoned"]] == ["kitchen-timer"]
    assert plan_rows(pl)["kitchen-timer"]["status"] == "tombstoned" and "removed on purpose, rule kitchen-timer" in pl["tombstoned"][0]["reason"]
    assert "Tombstoned: kitchen-timer" in cli._import_text(pl, False)
    interchange.apply(store, pl, HUMAN, "t")
    assert "kitchen-timer" not in projects(store) and store.get("brain:item/0001") is None


def test_removing_the_tombstone_brings_the_project_back_as_new(store, src):
    import_folder(store, src, allow_new=True)
    lifecycle.trash_project(store, "kitchen-timer", HUMAN)
    rules.remove_rule(store, HUMAN, "tombstone", "kitchen-timer")
    pl = importing.build_ticket_plan(store, src, allow_new=True)
    assert plan_rows(pl)["kitchen-timer"]["status"] == "new"


# ---------- 7.6 check 8: merge, re-run, undo ----------
def test_check8_merge_then_reimport_lands_new_tickets_in_the_target_and_undo_restores(store, src):
    import_folder(store, src, allow_new=True)
    store.project_new("other", "Other", HUMAN)
    mid = lifecycle.merge(store, "kitchen-timer", "other", HUMAN)["merge_id"]
    make_ticket(src, "backlog", "0009", "Arrives later", "kitchen-timer")
    pl = importing.build_ticket_plan(store, src, allow_new=True)
    row = plan_rows(pl)["kitchen-timer"]
    assert row["status"] == "alias" and row["slug"] == "other"  # the merge wrote the alias; the tombstone does not hide it
    interchange.apply(store, pl, HUMAN, "t")
    assert store.get("brain:item/0009")["project"] == "other" and store.get("brain:item/0001")["project"] == "other"
    assert "kitchen-timer" not in projects(store)
    lifecycle.merge_undo(store, mid, HUMAN, force=True)
    assert store.get("brain:item/0001")["project"] == "kitchen-timer"


# ---------- 7.6 check 9: sample data ----------
def test_check9_sample_load_then_remove_leaves_no_sample_record_and_every_file_has_an_event(store):
    before = store.query("project")
    r = sample.load(store, HUMAN)
    assert r["counts"]["create"] == 5
    assert all((p.get("origin") or {}).get("kind") == "sample" for p in store.query("project"))
    files = [p for p in store.ws.rglob("*.md")]
    refs_with_events = {e["ref"] for e in store.events(500) if e["ref"]}
    assert files and all(store.get(ref) for ref in refs_with_events)
    assert {rec["ref"] for rec in store.query("project") + store.query("item")} <= refs_with_events
    out = sample.remove(store, HUMAN)
    assert out["left"] == [] and store.query("project") == before == []
    assert not [x for x in store.query("item") if (x.get("origin") or {}).get("kind") == "sample"]
    assert rules.tombstones(store) == []  # no tombstone: loading again is allowed
    sample.load(store, HUMAN)
    assert sample.status(store)["loaded"] is True


def test_sample_is_human_only_and_never_part_of_import_or_populate(store, capsys):
    with pytest.raises(PMError) as e:
        sample.load(store, AGENT)
    assert e.value.exit_code == 4
    assert cli.main(["sample", "load", "--json"]) == 4
    capsys.readouterr()
    assert cli.main(["sample", "load", "--as-human", "--yes", "--json"]) == 0
    assert cli.main(["sample", "load", "--as-human", "--yes", "--json"]) == 6  # already loaded: no doubling
    capsys.readouterr()
    assert cli.main(["sample", "remove", "--as-human", "--yes", "--json"]) == 0
    capsys.readouterr()
    text = (Path(__file__).parents[1] / "scripts" / "populate-from-folder.sh").read_text()
    assert "--sample" not in text and "sample-" not in text and "fixtures" not in text  # the script never loads sample data


# ---------- 7.6 check 10: the source folder is byte-identical ----------
def test_check10_the_source_folder_hash_is_identical_before_and_after_every_operation(store, src, tmp_path, capsys):
    h0 = tree_hash(src)
    pl = importing.build_ticket_plan(store, src, interactive=True)
    importing.stage(store, pl, HUMAN)
    assert tree_hash(src) == h0
    import_folder(store, src, allow_new=True)
    store.project_new("other", "Other", HUMAN)
    for fn in (lambda: lifecycle.hide(store, "kitchen-timer", HUMAN), lambda: lifecycle.unhide(store, "kitchen-timer", HUMAN),
               lambda: lifecycle.archive(store, "kitchen-timer", HUMAN), lambda: lifecycle.restore(store, "kitchen-timer", HUMAN),
               lambda: rules.set_alias(store, HUMAN, "a b", "other"), lambda: rules.set_ignore(store, HUMAN, "zzz"),
               lambda: importing.build_ticket_plan(store, src, allow_new=True),
               lambda: lifecycle.trash_project(store, "kitchen-timer", HUMAN),
               lambda: rules.remove_rule(store, HUMAN, "tombstone", "kitchen-timer"),
               lambda: import_folder(store, src, allow_new=True),
               lambda: lifecycle.merge(store, "kitchen-timer", "other", HUMAN),
               lambda: cli.main(["import", str(src), "--profile", "brain", "--stage", "--json"])):
        fn()
        assert tree_hash(src) == h0
    capsys.readouterr()


# ---------- ready is the brain's, never ours ----------
def test_the_brain_ready_flag_is_kept_in_x_brain_and_never_sets_ready(store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0001", "Brain says ready", "kitchen-timer", ready="true")
    make_ticket(root, "backlog", "0002", "Brain says not", "kitchen-timer", ready="false")
    import_folder(store, root, allow_new=True)
    a, b = store.get("brain:item/0001"), store.get("brain:item/0002")
    assert a["x-brain"]["ready"] is True and b["x-brain"]["ready"] is False
    assert a["ready"] is False and b["ready"] is False


# ---------- rules file ----------
def test_rules_file_absent_or_old_store_starts_and_serves_with_no_migration(store, src):
    """A data directory with no rules file and with records from an older import is served as it is."""
    store.project_new("unknown", "unknown", HUMAN)  # what the older importer made from a placeholder
    store.item_new("unknown", "Old placeholder ticket", HUMAN)
    assert not rules.rules_path(store).exists()
    before = sorted(str(f.relative_to(store.root)) for f in store.root.rglob("*") if f.is_file() and "index" not in f.parts)
    client = TestClient(app)
    for path in ("/", "/projects", "/project/unknown", "/interchange", "/reference", "/healthz"):
        assert client.get(path).status_code == 200, path
    assert api.store().status()["projects"] == 1
    assert not rules.rules_path(store).exists()
    # serving pages wrote no record, event or rules file (the index is a cache and may change)
    assert before == sorted(str(f.relative_to(store.root)) for f in store.root.rglob("*") if f.is_file() and "index" not in f.parts)
    assert [p["id"] for p in store.query("project")] == ["unknown"] and store.query("item")[0]["project"] == "unknown"
    pl = importing.build_ticket_plan(store, src)
    assert [lp["slug"] for lp in pl["legacy_projects"]] == ["unknown"]  # reported with a command; not moved
    assert "pm project merge unknown unsorted" in pl["legacy_projects"][0]["suggest"]
    interchange.apply(store, pl, HUMAN, "t")
    assert store.query("item", project="unknown")[0]["title"] == "Old placeholder ticket" and "unknown" in projects(store)


def test_an_older_import_item_is_not_moved_by_new_rules_but_follows_a_changed_source_string(store, tmp_path):
    root = tmp_path / "t"
    f = make_ticket(root, "backlog", "0001", "Filed long ago", "homeserver / backups")
    store.project_new("homeserver-backups", "homeserver backups", HUMAN)  # made by the older importer from a messy name
    rec = {"pm_format": "1.0", "type": "item", "id": "0001", "source": "brain", "title": "Filed long ago", "project": "homeserver-backups",
           "kind": "task", "status": "backlog", "priority": "P2", "ready": False, "external_ids": {"brain": "0001"},
           "created": "2026-01-01", "updated": "2026-01-01",
           "x-brain": {"folder": "backlog", "file": f.name}, "body": "", "imported": True}  # no project_raw: an older record
    store.save(rec, HUMAN, "import.create")
    pl = importing.build_ticket_plan(store, root)
    assert pl["kept_local"] >= 1
    interchange.apply(store, pl, HUMAN, "t")
    assert store.get("brain:item/0001")["project"] == "homeserver-backups"  # held: the source string did not change
    make_ticket(root, "backlog", "0001", "Filed long ago", "homeserver-backups")  # the source now says something else
    interchange.apply(store, importing.build_ticket_plan(store, root), HUMAN, "t")
    assert store.get("brain:item/0001")["project"] == "homeserver-backups"
    make_ticket(root, "backlog", "0001", "Filed long ago", "kitchen-timer")
    store.project_new("kitchen-timer", "Kitchen timer", HUMAN)
    interchange.apply(store, importing.build_ticket_plan(store, root), HUMAN, "t")
    assert store.get("brain:item/0001")["project"] == "kitchen-timer"  # the source changed its mind: follow it


def test_invalid_rules_file_is_reported_falls_back_to_no_rules_and_imports_are_dry_run_only(store, src, capsys):
    rules.rules_path(store).parent.mkdir(parents=True, exist_ok=True)
    rules.rules_path(store).write_text("sources: [oops\n")
    doc, err = rules.load_safe(store)
    assert err and "cannot be read" in err and doc["tombstones"] == []
    pl = importing.build_ticket_plan(store, src, allow_new=True)
    assert pl["dry_run_only"] and pl["rules_error"] and pl["counts"]["create"] > 0
    with pytest.raises(PMError) as e:
        interchange.apply(store, pl, HUMAN, "t")
    assert "dry-run only" in e.value.message and not store.query("item")
    assert cli.main(["import", str(src), "--profile", "brain", "--json"]) == 0  # the dry run itself still works
    capsys.readouterr()
    client = TestClient(app)
    for path in ("/", "/projects", "/interchange"):
        assert client.get(path).status_code == 200  # the app keeps running
    assert rules.rules_path(store).read_text() == "sources: [oops\n"  # never overwritten


@pytest.mark.parametrize("text", ["- a list\n", "sources: {brain: {aliases: [x]}}\n", "sources: {brain: {aliases: {a: 'Not A Slug'}}}\n",
                                  "tombstones: [1]\n", "rules_format: 2\n", "sources: {brain: {placeholders: 3}}\n"])
def test_rules_validation_names_the_problem(store, text):
    rules.rules_path(store).parent.mkdir(parents=True, exist_ok=True)
    rules.rules_path(store).write_text(text)
    _, err = rules.load_safe(store)
    assert err and "cannot be read" in err


def test_aliases_and_tombstones_change_the_next_dry_run_and_nothing_else(store, src):
    import_folder(store, src, allow_new=True)
    h = tree_hash(store.ws)
    rules.set_alias(store, HUMAN, "  NEW repo   (career-eval) ", "career-eval")  # cosmetic differences in case and spacing
    rules.set_ignore(store, HUMAN, "homeserver / backups")
    assert tree_hash(store.ws) == h  # a rule change never rewrites a record
    pl = importing.build_ticket_plan(store, src, allow_new=True)
    rows = plan_rows(pl)
    assert rows["new repo (career-eval)"]["status"] == "alias" and rows["new repo (career-eval)"]["slug"] == "career-eval"
    assert rows["homeserver / backups"]["status"] == "ignored"
    assert tree_hash(store.ws) == h


def test_pm_rules_commands(store, tmp_path, capsys):
    assert cli.main(["rules", "alias", "x y", "demo", "--json"]) == 4  # human only
    capsys.readouterr()
    assert cli.main(["rules", "alias", "Old Name (new-name)", "new-name", "--as-human", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["key"] == "Old Name (new-name)"
    assert cli.main(["rules", "ignore-project", "scratch", "--as-human", "--yes", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["rules", "show", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]
    assert shown["aliases"] == {"Old Name (new-name)": "new-name"} and shown["ignore"] == ["scratch"] and "unknown" in shown["placeholders"]
    assert cli.main(["rules", "explain", "old name (NEW-name)", "--json"]) == 0
    ex = json.loads(capsys.readouterr().out)["data"]
    assert ex["status"] == "alias" and ex["slug"] == "new-name"
    assert cli.main(["rules", "explain", "homeserver / backups"]) == 0
    text = capsys.readouterr().out
    assert "messy" in text and "Unattended import: goes to Unsorted" in text and "backups" in text
    m = tmp_path / "map.yaml"
    m.write_text("aliases:\n  'new repo (my-app)': my-app\nprojects:\n  my-app: {title: 'My app', module: software, project_type: autopilot}\n")
    assert cli.main(["rules", "import-map", str(m), "--as-human", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {"op": "import-map", "aliases_added": 1, "projects_added": 1}
    assert cli.main(["rules", "import-map", str(m), "--as-human", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["aliases_added"] == 0  # running it twice changes nothing
    assert cli.main(["rules", "remove", "ignore", "scratch", "--as-human", "--yes", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["rules", "remove", "ignore", "scratch", "--as-human", "--yes", "--json"]) == 5
    capsys.readouterr()
    doc = yaml.safe_load(rules.rules_path(store).read_text())
    assert doc["rules_format"] == 1 and doc["projects"]["my-app"]["title"] == "My app"
    assert any(e["action"] == "rules.update" for e in store.events(50))


def test_rules_api_routes_agents_may_read_but_not_change(store):
    client = TestClient(app)
    assert client.get("/api/v1/rules").json()["data"]["placeholders"][0] == "unknown"
    assert client.get("/api/v1/rules/explain", params={"raw": "unknown"}).json()["data"]["status"] == "placeholder"
    assert client.post("/api/v1/rules", json={"op": "ignore", "raw": "x"}).status_code == 403
    assert client.post("/api/v1/sample/load").status_code == 403


def test_a_draft_project_map_still_works_as_an_overlay_with_a_deprecation_warning(store, src, tmp_path, capsys):
    m = tmp_path / "map.yaml"
    m.write_text("aliases:\n  'new repo (career-eval)': career-eval\nprojects:\n  career-eval: {title: 'Career evaluation'}\n")
    assert cli.main(["import", str(src), "--profile", "brain", "--project-map", str(m), "--json", "--summary"]) == 0
    out = json.loads(capsys.readouterr().out)["data"]
    assert any("deprecated" in w for w in out["warnings"])
    assert [r["status"] for r in out["projects_found"] if r["key"] == "new repo (career-eval)"] == ["alias"]
    assert not rules.rules_path(store).exists()  # an overlay is never saved


# ---------- the dry-run header, staged plans ----------
def test_dry_run_header_names_folder_branch_and_short_commit_when_it_is_a_working_copy(store, src, tmp_path, monkeypatch, capsys):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "git"
    fake.write_text('#!/bin/sh\ncase "$*" in *--abbrev-ref*) echo feature-x;; *--short*) echo abc1234;; *) exit 1;; esac\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    assert cli.main(["import", str(src), "--profile", "brain"]) == 0
    head = capsys.readouterr().out.splitlines()[0]
    assert head == f"Folder {src}, branch feature-x, commit abc1234"
    pl = importing.build_ticket_plan(store, src)
    assert pl["source"]["branch"] == "feature-x" and pl["source"]["commit"] == "abc1234"


def test_header_without_git_names_only_the_folder(store, src, monkeypatch, capsys):
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.delenv("PM_SOURCE_BRANCH", raising=False)
    monkeypatch.delenv("PM_SOURCE_COMMIT", raising=False)
    pl = importing.build_ticket_plan(store, src)
    assert pl["source"]["branch"] is None and pl["source"]["commit"] is None
    assert cli._import_text(pl, False).splitlines()[0] == f"Folder {src}"
    monkeypatch.setenv("PM_SOURCE_BRANCH", "main")
    monkeypatch.setenv("PM_SOURCE_COMMIT", "0a1b2c3")
    assert importing.build_ticket_plan(store, src)["source"]["commit"] == "0a1b2c3"  # the host wrapper's values


def test_stage_saves_a_plan_that_expires_after_seven_days_and_opens_at_its_url(store, src, capsys):
    assert cli.main(["import", str(src), "--profile", "brain", "--stage", "--json", "--summary"]) == 0
    out = json.loads(capsys.readouterr().out)["data"]
    pid = out["plan_id"]
    assert out["review_url"] == f"/import/plans/{pid}" and (store.ws / "inbox" / "plans" / f"{pid}.json").is_file()
    doc = importing.load_plan(store, pid)
    exp = datetime.strptime(doc["expires"], "%Y-%m-%dT%H:%M:%SZ")
    made = datetime.strptime(doc["created"], "%Y-%m-%dT%H:%M:%SZ")
    assert exp - made == timedelta(days=7) and doc["expired"] is False and doc["state"] == "pending"
    assert store.query("item") == []  # staging changed no record
    doc["expires"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    importing._save_plan(store, doc)
    assert importing.load_plan(store, pid)["expired"] is True
    with pytest.raises(PMError) as e:
        importing.apply_plan(store, pid, HUMAN)
    assert "expired" in e.value.message
    assert importing.purge_expired(store) == 1
    with pytest.raises(PMError) as e:
        importing.load_plan(store, pid)
    assert e.value.code == "NOT_FOUND"
    with pytest.raises(PMError):
        importing.load_plan(store, "plan-../../etc")  # a plan id is matched against a pattern, never used as a path


def test_a_staged_plan_is_applied_by_a_human_with_choices_saved_as_rules_and_agents_are_refused(store, src):
    pl = importing.build_ticket_plan(store, src, interactive=True)
    pid = importing.stage(store, pl, AGENT)["id"]
    with pytest.raises(PMError) as e:
        importing.apply_plan(store, pid, AGENT)
    assert e.value.exit_code == 4
    with pytest.raises(PMError) as e:
        importing.apply_plan(store, pid, HUMAN)  # the messy name has no choice yet
    assert e.value.code == "VALIDATION" and not store.query("item")
    form = {"key-0": "homeserver / backups", "choice-0": "unsorted", "key-1": "new repo (career-eval)", "choice-1": "create:career-eval"}
    choices = importing.parse_choices(importing.replan(store, importing.load_plan(store, pid))["projects_found"], form)
    res = importing.apply_plan(store, pid, HUMAN, choices)
    assert res["rules_saved"] == {"alias": 2, "ignore": 0}
    assert store.get("brain:item/0003")["project"] == "unsorted" and store.get("brain:item/0004")["project"] == "career-eval"
    aliases = rules.load(store)["sources"]["brain"]["aliases"]
    assert aliases == {"homeserver / backups": "unsorted", "new repo (career-eval)": "career-eval"}
    assert importing.load_plan(store, pid)["state"] == "applied"
    h = importing.history(store)
    assert len(h) == 1 and h[0]["plan_id"] == pid and h[0]["source"]["kind"] == "ticket-folder" and h[0]["counts"]["create"] >= 4
    again = importing.build_ticket_plan(store, src, allow_new=True)  # the next import is deterministic and silent
    assert not again["blocking"] and again["counts"]["create"] == 0 and again["counts"]["update"] == 0


def test_a_bundle_with_a_messy_project_name_is_resolved_like_a_ticket_folder(store):
    header = {"pm_format": "1.0", "type": "bundle", "id": "b1", "source": "duet", "mode": "upsert"}
    item = {"pm_format": "1.0", "type": "item", "id": "d-1", "source": "duet", "title": "From a bundle", "project": "Team / Ops",
            "kind": "task", "status": "backlog", "ready": False, "created": "2026-01-01", "updated": "2026-01-01"}
    pl = importing.build_bundle_plan(store, header, [item], interactive=True)
    assert plan_rows(pl)["Team / Ops"]["status"] == "messy" and pl["blocking"]
    pl = importing.build_bundle_plan(store, header, [item], interactive=True, choices={"Team / Ops": {"action": "unsorted"}})
    assert not pl["blocking"]
    interchange.apply(store, pl, HUMAN, "b1")
    assert store.get("duet:item/d-1")["project"] == "unsorted"
    clean = {**item, "id": "d-2", "project": "ghost"}  # a clean slug is a reference: unknown projects are still an error
    assert importing.build_bundle_plan(store, header, [clean])["errors"]


def test_import_summary_json_carries_the_review_data(store, src, capsys):
    assert cli.main(["import", str(src), "--profile", "brain", "--json", "--summary"]) == 0
    out = json.loads(capsys.readouterr().out)["data"]
    assert {r["status"] for r in out["projects_found"]} == {"placeholder", "messy", "new"}
    assert out["source"]["folder"] == str(src) and out["skipped_files"] == [] and out["operations"] == []
    assert cli.main(["import", str(src), "--profile", "brain", "--apply", "--json"]) == 4  # an agent cannot apply
    capsys.readouterr()
