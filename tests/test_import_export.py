"""TICKET-0033: import and export. Dry run by default, idempotent, all or nothing, never deleting, gates safe, lossless round trip,
unknown major versions kept apart, and hostile input handled safely."""

import copy
import json
import os
import random
from pathlib import Path

import pytest

from conftest import AGENT, HUMAN, make_ticket, tree_hash
from pm import cli, importing, interchange, records
from pm.errors import PMError

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "fixtures" / "examples"


def run(capsys, *argv, ok=0):
    capsys.readouterr()
    code = cli.main([*argv, "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert code == ok, (argv, code, doc)
    return doc


def workspace_files(store) -> dict[str, bytes]:
    return {str(p.relative_to(store.ws)): p.read_bytes() for p in sorted(store.ws.rglob("*")) if p.is_file() and p.name != ".lock"}


def bundle(n_items=3, source="example-agent", project="demo", **item_extra):
    header = {"pm_format": "1.1", "type": "bundle", "id": "b-test", "source": source, "mode": "upsert", "generated": "2026-12-18"}
    recs = [{"pm_format": "1.1", "type": "item", "id": f"{i:04d}", "source": source, "title": f"Item {i}", "project": project, "kind": "task",
             "status": "backlog", "ready": False, "created": "2026-12-18", "updated": "2026-12-18", **item_extra} for i in range(1, n_items + 1)]
    return header, recs


def write_jsonl(path: Path, header: dict, recs: list[dict]) -> Path:
    path.write_text(interchange.to_jsonl(header, recs))
    return path


@pytest.fixture()
def demo(store):
    store.project_new("demo", "Demo", HUMAN)
    return store


def plan_of(st, header, recs, **kw):
    return importing.build_bundle_plan(st, header, recs, **kw)


# ---------- dry run, idempotence, all or nothing, never deletes, ready false ----------
def test_import_is_a_dry_run_by_default_and_writes_nothing(demo, capsys, tmp_path):
    header, recs = bundle()
    f = write_jsonl(tmp_path / "b.jsonl", header, recs)
    before = workspace_files(demo)
    events = len(demo.events(1000))
    doc = run(capsys, "import", str(f))
    assert doc["data"]["counts"]["create"] == 3 and doc["data"]["applied"] is None
    run(capsys, "import", str(f), "--dry-run")
    assert workspace_files(demo) == before and len(demo.events(1000)) == events
    run(capsys, "import", str(f), "--dry-run", "--apply", ok=2)
    assert demo.query("item", source="example-agent") == []


def test_apply_is_refused_for_agents_and_changes_nothing(demo, capsys, tmp_path):
    f = write_jsonl(tmp_path / "b.jsonl", *bundle())
    before = workspace_files(demo)
    assert run(capsys, "import", str(f), "--apply", ok=4)["error"]["code"] == "GATE_HUMAN_ONLY"
    with pytest.raises(PMError) as e:
        interchange.apply(demo, plan_of(demo, *bundle()), AGENT)
    assert e.value.exit_code == 4
    assert workspace_files(demo) == before


def test_three_runs_are_idempotent(demo, capsys, tmp_path):
    f = write_jsonl(tmp_path / "b.jsonl", *bundle(4))
    first = run(capsys, "import", str(f), "--apply", "--as-human", "--yes")["data"]
    assert first["applied"] == {"create": 4, "update": 0, "skip": 0}
    snap = workspace_files(demo)
    for _ in range(2):  # run two and run three change nothing
        dry = run(capsys, "import", str(f))["data"]
        assert dry["counts"] == {"create": 0, "update": 0, "skip": 4, "invalid": 0}
        again = run(capsys, "import", str(f), "--apply", "--as-human", "--yes")["data"]
        assert again["applied"] == {"create": 0, "update": 0, "skip": 4}
        assert workspace_files(demo) == snap


def test_ticket_folder_import_is_idempotent_over_three_runs(demo, tickets):
    importing_args = dict(allow_new=True)
    snaps = []
    for _ in range(3):
        pl = importing.build_ticket_plan(demo, tickets, **importing_args)
        interchange.apply(demo, pl, HUMAN, "t")
        snaps.append(workspace_files(demo))
    assert snaps[0] == snaps[1] == snaps[2]


def test_apply_is_all_or_nothing_when_one_record_is_invalid(demo):
    header, recs = bundle(3)
    recs[1]["status"] = "finished"
    pl = plan_of(demo, header, recs)
    assert pl["counts"]["invalid"] == 1
    before = workspace_files(demo)
    with pytest.raises(PMError) as e:
        interchange.apply(demo, pl, HUMAN)
    assert e.value.code == "VALIDATION" and workspace_files(demo) == before


def test_a_failure_in_the_middle_of_apply_rolls_everything_back(demo, monkeypatch):
    demo.item_new("demo", "Existing", HUMAN)
    header, recs = bundle(5)
    recs.append({**recs[0], "id": "0100", "title": "Second project item", "project": "demo"})
    pl = plan_of(demo, header, recs)
    before = workspace_files(demo)
    index_before = demo.query("item")
    real_save, calls = demo.save, {"n": 0}

    def flaky(rec, actor, action, detail=None):
        calls["n"] += 1
        if calls["n"] == 4:
            raise OSError("disk went away")
        return real_save(rec, actor, action, detail)

    monkeypatch.setattr(demo, "save", flaky)
    with pytest.raises(OSError):
        interchange.apply(demo, pl, HUMAN, "b-test")
    monkeypatch.undo()
    assert calls["n"] == 4
    assert workspace_files(demo) == before  # three files had been written; all are gone again
    assert demo.query("item") == index_before
    assert demo.events(1)[0]["action"] == "import.rollback"


def test_rollback_restores_an_updated_record_to_its_old_bytes(demo, monkeypatch):
    header, recs = bundle(2)
    interchange.apply(demo, plan_of(demo, header, recs), HUMAN)
    changed = [{**r, "title": r["title"] + " v2", "updated": "2030-01-01"} for r in recs]
    pl = plan_of(demo, header, changed)
    assert pl["counts"]["update"] == 2
    before = workspace_files(demo)
    real, n = demo.save, {"n": 0}

    def second_fails(rec, actor, action, detail=None):
        n["n"] += 1
        if n["n"] == 2:
            raise OSError("boom")
        return real(rec, actor, action, detail)

    monkeypatch.setattr(demo, "save", second_fails)
    with pytest.raises(OSError):
        interchange.apply(demo, pl, HUMAN)
    monkeypatch.undo()
    assert workspace_files(demo) == before


def test_an_import_never_deletes(demo, capsys, tmp_path):
    f1 = write_jsonl(tmp_path / "one.jsonl", *bundle(3))
    run(capsys, "import", str(f1), "--apply", "--as-human", "--yes")
    before = workspace_files(demo)
    header, recs = bundle(1)  # a later bundle that no longer lists items 2 and 3
    f2 = write_jsonl(tmp_path / "two.jsonl", header, recs)
    run(capsys, "import", str(f2), "--apply", "--as-human", "--yes")
    after = workspace_files(demo)
    assert set(before) <= set(after) and all(after[k] == before[k] for k in before)
    assert {i["id"] for i in demo.query("item", source="example-agent")} == {"0001", "0002", "0003"}
    # even a mirrored ticket that vanished from its folder stays
    make_ticket(tmp_path / "t", "backlog", "0007", "Gone later", "demo")
    interchange.apply(demo, importing.build_ticket_plan(demo, tmp_path / "t", allow_new=True), HUMAN)
    (tmp_path / "t" / "backlog" / next(p.name for p in (tmp_path / "t" / "backlog").iterdir())).unlink()
    interchange.apply(demo, importing.build_ticket_plan(demo, tmp_path / "t", allow_new=True), HUMAN)
    assert demo.get("brain:item/0007")


def test_ready_is_forced_false_on_create_and_never_raised_on_update(demo):
    header, recs = bundle(2)
    recs[0]["ready"] = True
    recs[1]["status"] = "done"  # history is kept, flagged imported
    interchange.apply(demo, plan_of(demo, header, recs), HUMAN)
    first, second = demo.get("example-agent:item/0001"), demo.get("example-agent:item/0002")
    assert first["ready"] is False and second["ready"] is False and second["status"] == "done" and second["imported"] is True
    demo.item_set(first["ref"], {"ready": True}, HUMAN)
    again = [{**r, "ready": True, "title": r["title"] + "!", "updated": "2030-01-01"} for r in recs]
    interchange.apply(demo, plan_of(demo, header, again), HUMAN)
    assert demo.get(first["ref"])["ready"] is True  # the person's choice stays
    assert demo.get(second["ref"])["ready"] is False  # an import cannot raise it


def test_provenance_is_recorded_on_every_imported_record(demo):
    header, recs = bundle(1)
    interchange.apply(demo, plan_of(demo, header, recs), HUMAN, "b-test")
    rec = demo.get("example-agent:item/0001")
    assert rec["x-pm"]["bundle"] == "b-test" and rec["x-pm"]["imported_by"] == HUMAN.name
    assert any(e["action"] == "import.apply" and e["detail"]["bundle"] == "b-test" for e in demo.events(10))


# ---------- conflicts ----------
def test_a_stale_incoming_record_is_a_conflict_until_the_caller_chooses(demo, capsys, tmp_path):
    header, recs = bundle(1)
    interchange.apply(demo, plan_of(demo, header, [{**recs[0], "updated": "2026-12-20"}]), HUMAN)
    stale = write_jsonl(tmp_path / "stale.jsonl", header, [{**recs[0], "title": "Older edit", "updated": "2026-12-10"}])
    before = workspace_files(demo)
    doc = run(capsys, "import", str(stale), ok=6)
    assert doc["error"]["code"] == "CONFLICT" and doc["error"]["details"]["conflicts"][0]["ref"] == "example-agent:item/0001"
    assert run(capsys, "import", str(stale), "--apply", "--as-human", "--yes", ok=6)["error"]["code"] == "CONFLICT"
    assert workspace_files(demo) == before
    for choice in ("skip", "newer"):
        out = run(capsys, "import", str(stale), "--on-conflict", choice)["data"]
        assert out["counts"]["skip"] == 1 and out["conflicts"][0]["incoming_updated"] == "2026-12-10"
    run(capsys, "import", str(stale), "--on-conflict", "newer", "--apply", "--as-human", "--yes")
    assert demo.get("example-agent:item/0001")["title"] == "Item 1"  # the later stored record wins
    fresh = write_jsonl(tmp_path / "fresh.jsonl", header, [{**recs[0], "title": "Newer edit", "updated": "2026-12-25"}])
    run(capsys, "import", str(fresh), "--apply", "--as-human", "--yes")
    assert demo.get("example-agent:item/0001")["title"] == "Newer edit"


# ---------- round trip ----------
def comparable(rec: dict, header: dict) -> dict:
    """A record as an import would store it, minus what an import deliberately adds or forces (provenance, imported flag)."""
    r = interchange._normalise(copy.deepcopy(rec), header)
    for k in ("x-pm", "imported"):
        r.pop(k, None)
    r["body"] = records.canonical_body(r.get("body"))
    return r


def load_example(path: Path) -> list[dict]:
    if path.suffix == ".txt":
        return interchange.read_bundle(text=path.read_text())[1]
    return [records.parse(path.read_text())]


def example_files():
    return [EX / n for n in ("item-7-1.md", "question-7-2.md", "decision-7-3.md", "run-7-5.md", "paste-7-6.txt", "osint/note.md", "osint/artifact.md")]


@pytest.mark.parametrize("path", example_files(), ids=lambda p: p.name)
def test_every_example_in_the_interchange_document_round_trips_without_loss(store, path):
    for slug in ("kitchen-timer", "kitchen-app"):
        store.project_new(slug, slug.title(), HUMAN)
    recs = load_example(path)
    header = interchange.read_bundle(text=path.read_text())[0] if path.suffix == ".txt" else {"source": recs[0]["source"]}
    interchange.apply(store, plan_of(store, header, recs), HUMAN)
    _, exported = interchange.export_project(store, None)
    by_ref = {r["ref"]: r for r in exported}
    for rec in recs:
        want = comparable(rec, header)
        got = by_ref[want["ref"]]
        for k in ("x-pm", "imported"):
            got = {a: b for a, b in got.items() if a != k}
        if want["type"] == "item":
            want["ready"] = False
        assert got == want, path.name
    # and a second trip through a fresh store changes nothing
    wanted = {comparable(r, header)["ref"] for r in recs}
    other = type(store)(store.root.parent / "second")
    other.init(confirm=True)
    for slug in ("kitchen-timer", "kitchen-app"):
        other.project_new(slug, slug.title(), HUMAN)
    carried = [r for r in exported if r["ref"] in wanted]
    interchange.apply(other, plan_of(other, {"source": "pm"}, carried), HUMAN)
    again = {r["ref"]: r for r in interchange.export_project(other, None)[1] if r["ref"] in wanted}
    strip = lambda r: {k: v for k, v in r.items() if k not in ("x-pm", "imported")}  # noqa: E731
    assert {k: strip(v) for k, v in again.items()} == {r["ref"]: strip(r) for r in carried}


def test_the_bundle_directory_example_round_trips_through_a_directory_export(store, tmp_path):
    header, recs = interchange.read_bundle(path=str(EX / "bundle-dir"))
    interchange.apply(store, plan_of(store, header, recs, allow_new=True), HUMAN, header["id"])
    out = tmp_path / "out"
    h, exported = interchange.export_project(store, "kitchen-app")
    interchange.write_dir(h, exported, out, store)
    h2, again = interchange.read_bundle(path=str(out))
    assert {r["ref"] for r in again} == {r["ref"] for r in exported}
    other = type(store)(tmp_path / "other")
    other.init(confirm=True)
    interchange.apply(other, plan_of(other, h2, again, allow_new=True), HUMAN, "round-trip")
    assert sorted(r["ref"] for r in interchange.export_project(other, "kitchen-app")[1]) == sorted(r["ref"] for r in exported)
    item = other.get("claude-code:item/import-0002")
    assert item["status"] == "in-progress" and item["external_ids"] == {"claude-code": "todo-line-14"} and item["ready"] is False
    assert item["x-claude-code"] == {"origin": "TODO.md:14", "confidence": "medium"}


def test_the_brain_ticket_example_matches_its_native_form(store):
    store.project_new("kitchen-timer", "Kitchen timer", HUMAN)
    interchange.apply(store, importing.build_ticket_plan(store, EX / "brain-tree" / "tickets", allow_new=True), HUMAN)
    got = store.get("brain:item/0042")
    want = records.parse((EX / "item-7-1.md").read_text())
    for k in ("title", "project", "kind", "status", "priority", "estimate", "ready", "human-required", "blocked", "depends_on",
              "created", "updated", "external_ids"):
        assert got.get(k) == want.get(k), k
    assert got["body"] == records.canonical_body(want["body"])  # copied verbatim


def test_every_native_dropped_item_survives_an_export_and_import(store, tmp_path):
    """`dropped` is a native status; it is lossy only toward the brain, which has no such folder (documented in docs/interchange.md)."""
    store.project_new("demo", "Demo", HUMAN)
    header, recs = bundle(1, status="dropped")
    interchange.apply(store, plan_of(store, header, recs), HUMAN)
    h, exported = interchange.export_project(store, "demo")
    assert [r["status"] for r in exported if r["type"] == "item"] == ["dropped"]


def test_blobs_travel_with_artifacts_and_are_checked_by_hash(store, tmp_path):
    a = store.artifact_put(b"hello blob\n", "page.txt", HUMAN, tags=["t"])
    h, recs = interchange.export_project(store, None)
    out = tmp_path / "out"
    interchange.write_dir(h, recs, out, store)
    assert (out / "blobs" / a["sha256"]).read_bytes() == b"hello blob\n"
    other = type(store)(tmp_path / "other")
    other.init(confirm=True)
    h2, r2 = interchange.read_bundle(path=str(out))
    interchange.apply(other, plan_of(other, h2, r2), HUMAN, "blobs")
    assert other.artifact_verify() == {"checked": 1, "corrupt": [], "missing": []}
    (out / "blobs" / a["sha256"]).write_bytes(b"tampered")
    with pytest.raises(PMError) as e:
        interchange.read_bundle(path=str(out))
    assert "hash" in e.value.message


def test_export_cli_formats(demo, capsys, tmp_path):
    header, recs = bundle(2)
    interchange.apply(demo, plan_of(demo, header, recs), HUMAN)
    d, f = tmp_path / "dir", tmp_path / "x.jsonl"
    assert run(capsys, "export", "--project", "demo", "--out", str(d))["data"]["records"] == 3
    assert run(capsys, "export", "--all", "--out", str(f), "--format", "jsonl")["data"]["records"] == 3
    assert (d / "bundle.yaml").exists() and json.loads(f.read_text().splitlines()[0])["type"] == "bundle"
    run(capsys, "export", ok=2)


# ---------- unknown major goes to rejected ----------
def test_unknown_major_record_is_kept_in_rejected_with_a_note(demo, capsys, tmp_path):
    header, recs = bundle(2)
    recs[1]["pm_format"] = "2.0"
    f = write_jsonl(tmp_path / "mixed.jsonl", header, recs)
    doc = run(capsys, "import", str(f), ok=3)
    assert doc["error"]["code"] == "VALIDATION"
    rej = demo.ws / "inbox" / "rejected"
    files = sorted(p.name for p in rej.iterdir())
    note = next(p for p in rej.iterdir() if p.name.endswith(".why.txt"))
    assert len(files) == 2 and "unknown major" in note.read_text() and "2.0" in note.read_text()
    assert demo.query("item", source="example-agent") == []
    assert run(capsys, "import", str(f), "--apply", "--as-human", "--yes", ok=3) and demo.query("item", source="example-agent") == []


def test_unknown_major_bundle_header_is_kept_whole(demo, capsys, tmp_path):
    header, recs = bundle(2)
    f = write_jsonl(tmp_path / "future.jsonl", {**header, "pm_format": "3.0"}, recs)
    cli.main(["import", str(f), "--json"])
    capsys.readouterr()
    rej = demo.ws / "inbox" / "rejected"
    assert (rej / "future.jsonl").exists() and "unknown major" in (rej / "future.jsonl.why.txt").read_text()


def test_rejected_files_are_never_indexed_as_records(demo):
    interchange.reject(demo, "x.md", b"---\npm_format: '2.0'\ntype: item\nid: '9'\n---\n", "unknown major")
    assert demo.reindex_report() == {"records": 1, "unreadable": []} and demo.unreadable() == []


def test_inbox_scan_moves_refused_files_and_leaves_good_ones(demo, capsys):
    inbox = demo.ws / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    good = records.dump({"pm_format": "1.1", "type": "note", "id": "n1", "source": "example-agent", "title": "Fine",
                         "created": "2026-12-18", "updated": "2026-12-18", "body": "ok"})
    (inbox / "good.md").write_text(good)
    (inbox / "future.md").write_text(good.replace("1.1", "2.0"))
    (inbox / "broken.md").write_text("---\nid: [unclosed\n---\n")
    (inbox / "bad-record.md").write_text(good.replace("type: note", "type: item"))
    (inbox / "binary.jsonl").write_bytes(b"\xff\xfe\x00 not text")
    (inbox / "link.md").symlink_to(inbox / "good.md")
    d = inbox / "dir-bundle"
    d.mkdir()
    (d / "bundle.yaml").write_text("pm_format: '1.1'\ntype: bundle\nid: b\nrecords: ['../../outside.md']\n")
    out = run(capsys, "inbox", "scan")["data"]
    assert out["staged"] == ["good.md"]
    assert {r["name"] for r in out["rejected"]} == {"future.md", "broken.md", "bad-record.md", "binary.jsonl", "link.md", "dir-bundle"}
    rej = inbox / "rejected"
    for r in out["rejected"]:
        assert (rej / f"{r['name']}.why.txt").read_text().strip()
    assert (inbox / "good.md").exists() and not (inbox / "future.md").exists()
    assert demo.query("note") == []  # scanning applies nothing


# ---------- hostile input ----------
BAD_PATHS = ["../escape.md", "/etc/hostname", "a/../../escape.md", "items/../../../x", "", "ok.md\x00.txt", 7, None, ["x"]]


@pytest.mark.parametrize("name", BAD_PATHS, ids=repr)
def test_path_traversal_in_a_bundle_directory_is_refused(tmp_path, name):
    d = tmp_path / "b"
    d.mkdir()
    (tmp_path / "escape.md").write_text("---\ntype: item\nid: x\n---\n")
    (d / "bundle.yaml").write_text(json.dumps({"pm_format": "1.1", "type": "bundle", "id": "b", "records": [name]}))
    with pytest.raises(PMError) as e:
        interchange.read_bundle(path=str(d))
    assert e.value.code == "VALIDATION"


def test_symbolic_links_are_refused_in_bundle_directories(tmp_path):
    d = tmp_path / "b"
    (d / "items").mkdir(parents=True)
    secret = tmp_path / "secret.md"
    secret.write_text("---\ntype: item\nid: x\n---\n")
    (d / "link.md").symlink_to(secret)  # to a file outside
    (d / "items" / "inside.md").write_text("---\ntype: item\nid: y\n---\n")
    (d / "alias.md").symlink_to(d / "items" / "inside.md")  # to a file inside: still refused
    for name in ("link.md", "alias.md"):
        (d / "bundle.yaml").write_text(json.dumps({"pm_format": "1.1", "type": "bundle", "id": "b", "records": [name]}))
        with pytest.raises(PMError):
            interchange.read_bundle(path=str(d))
    real = tmp_path / "realdir"
    (real / "sub").mkdir(parents=True)
    (real / "sub" / "r.md").write_text("---\ntype: item\nid: z\n---\n")
    (d / "linkdir").symlink_to(real)
    (d / "bundle.yaml").write_text(json.dumps({"pm_format": "1.1", "type": "bundle", "id": "b", "records": ["linkdir/sub/r.md"]}))
    with pytest.raises(PMError):
        interchange.read_bundle(path=str(d))
    (d / "bundle.yaml").unlink()
    (d / "bundle.yaml").symlink_to(tmp_path / "secret.md")
    with pytest.raises(PMError):
        interchange.read_bundle(path=str(d))


def test_symlinked_blobs_are_refused(tmp_path):
    d = tmp_path / "b"
    (d / "blobs").mkdir(parents=True)
    (d / "bundle.yaml").write_text(json.dumps({"pm_format": "1.1", "type": "bundle", "id": "b", "records": []}))
    target = tmp_path / "t"
    target.write_bytes(b"x")
    import hashlib
    (d / "blobs" / hashlib.sha256(b"x").hexdigest()).symlink_to(target)
    with pytest.raises(PMError):
        interchange.read_bundle(path=str(d))


def test_huge_bodies_and_files_are_refused_safely(demo, tmp_path, monkeypatch):
    header, recs = bundle(1)
    recs[0]["body"] = "x" * (interchange.MAX_BODY + 1)
    pl = plan_of(demo, header, recs)
    assert pl["counts"]["invalid"] == 1 and pl["counts"]["create"] == 0
    monkeypatch.setattr(interchange, "MAX_BUNDLE_BYTES", 1000)
    big = tmp_path / "big.jsonl"
    big.write_text(("x" * 100 + "\n") * 50)
    with pytest.raises(PMError):
        interchange.read_bundle(path=str(big))
    with pytest.raises(PMError):
        interchange.read_bundle(text="y" * 2000)
    monkeypatch.undo()
    monkeypatch.setattr(interchange, "MAX_BUNDLE_RECORDS", 5)
    many = "\n".join(json.dumps({"type": "note", "id": str(i)}) for i in range(6))
    with pytest.raises(PMError):
        interchange.read_bundle(text=many)


def test_oversize_record_file_in_a_directory_is_refused(tmp_path, monkeypatch):
    d = tmp_path / "b"
    d.mkdir()
    (d / "r.md").write_text("---\ntype: note\nid: n\n---\n" + "z" * 2000)
    (d / "bundle.yaml").write_text(json.dumps({"pm_format": "1.1", "type": "bundle", "id": "b", "records": ["r.md"]}))
    monkeypatch.setattr(interchange, "MAX_RECORD_FILE", 1000)
    with pytest.raises(PMError):
        interchange.read_bundle(path=str(d))


def test_yaml_tricks_are_errors_not_crashes(tmp_path):
    bomb = "---\na: &a [x,x,x,x,x,x,x,x,x]\nb: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a]\nc: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b]\nd: [*c,*c,*c,*c,*c,*c,*c,*c,*c]\n---\n"
    for text in (bomb, "---\nx: !!python/object/apply:os.system ['true']\n---\n", "---\n" + "k: v\n" * 80000 + "---\n", "---\n[unclosed\n---\n"):
        with pytest.raises(Exception):  # a YAML error or the size limit: never a result, never a hang, never code run
            records.parse(text)
    assert records.parse("---\nid: 1\n---\nbody\n")["body"] == "body"


def test_yaml_tricks_in_a_bundle_are_reported_as_validation_errors(tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    (d / "r.md").write_text("---\na: &a [x]\nb: *a\n---\n")
    (d / "bundle.yaml").write_text(json.dumps({"pm_format": "1.1", "type": "bundle", "id": "b", "records": ["r.md"]}))
    with pytest.raises(Exception):
        interchange.read_bundle(path=str(d))


def test_non_object_lines_and_wrong_types_are_refused(demo):
    for text in ('[1, 2, 3]', '{"type": "bundle"}\n"just text"', '{"type":"bundle","id":"b"}\n[]'):
        try:
            header, recs = interchange.read_bundle(text=text)
        except PMError as e:
            assert e.code == "VALIDATION"
        else:
            assert plan_of(demo, header, recs)["counts"]["create"] == 0
    pl = plan_of(demo, {"source": "example-agent"}, [{"type": ["item"], "id": ["x"], "source": 5}, {"type": "item"}, {}])
    assert pl["counts"]["invalid"] == 3 and pl["counts"]["create"] == 0


def test_extra_and_unknown_fields_are_kept_through_import_and_export(demo):
    header, recs = bundle(1)
    recs[0].update({"zz_future": {"deep": [1, {"x": None}]}, "x-vendor": {"k": "v", "n": [1, 2]}, "unicode é": "ok", "a.b": 1})
    interchange.apply(demo, plan_of(demo, header, recs), HUMAN)
    got = next(r for r in interchange.export_project(demo, "demo")[1] if r["type"] == "item")
    for k in ("zz_future", "x-vendor", "unicode é", "a.b"):
        assert got[k] == recs[0][k]
    demo.reindex()
    assert demo.get(got["ref"])["zz_future"] == {"deep": [1, {"x": None}]}


def test_path_like_ids_and_filenames_cannot_escape_the_workspace(demo, tmp_path):
    header, recs = bundle(1)
    for evil in ("../../outside", "/abs/path", "a/b", "..", "x\x00y", "‮"):
        recs = [{**bundle(1)[1][0], "id": evil, "title": evil}]
        pl = plan_of(demo, header, recs)
        try:
            interchange.apply(demo, pl, HUMAN)
        except PMError:
            pass
    created = [p for p in tmp_path.rglob("*") if p.is_file() and demo.root not in p.parents and "pytest" not in str(p) and p.name == "outside.md"]
    assert created == [] and not (demo.root.parent / "outside.md").exists()
    for p in demo.ws.rglob("*.md"):
        assert demo.ws in p.resolve().parents


def test_random_damage_to_bundles_never_crashes_planning_or_leaks_into_the_store(demo):
    rng = random.Random(7)
    header, recs = bundle(3)
    junk = [None, True, 0, -5, "", "x" * 40, [], {}, ["a"], {"k": 1}, "../x", 10 ** 25]
    for _ in range(300):
        damaged = copy.deepcopy(recs)
        for r in damaged:
            for _ in range(rng.randint(0, 3)):
                key = rng.choice(list(r) + ["new-key"])
                r[key] = rng.choice(junk)
        pl = plan_of(demo, header, damaged)
        assert isinstance(pl["counts"], dict)
        if pl["counts"]["invalid"] == 0:
            assert all(o["action"] in ("create", "update", "skip") for o in pl["operations"])
    assert demo.query("item", source="example-agent") == []  # planning wrote nothing
