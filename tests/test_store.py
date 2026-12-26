"""TICKET-0031: the file store. Atomic writes, locking, never-reused ids, the rebuildable index, record kinds, spec and lens."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import AGENT, HUMAN
from pm import records
from pm.errors import PMError
from pm.kinds import MODES, check_fields, sniff_media_type, spec_status
from pm.store import Store

ROOT = Path(__file__).resolve().parent.parent


# ---------- atomic writes ----------
def test_atomic_write_failure_leaves_old_file_and_no_temp(tmp_path, monkeypatch):
    f = tmp_path / "rec.md"
    records.atomic_write(f, "old\n")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        records.atomic_write(f, "new but never finished\n")
    assert f.read_text() == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["rec.md"]


def test_atomic_write_crash_before_fsync_leaves_no_partial_record(tmp_path, monkeypatch):
    f = tmp_path / "x" / "rec.md"
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(RuntimeError("killed")))
    with pytest.raises(RuntimeError):
        records.atomic_write(f, "---\nid: 1\n---\n")
    assert not f.exists() and list(f.parent.iterdir()) == []


CHILD_WRITER = """
import sys
from pm.store import Store
from pm.errors import Actor
s = Store()
a = Actor('child', 'agent', 'cli')
i = 0
while True:
    i += 1
    s.item_log(sys.argv[1], 'line %d ' % i + 'x' * 2000, a)
"""


def test_killed_writer_never_leaves_a_partial_record(store):
    store.project_new("demo", "Demo", AGENT)
    item = store.item_new("demo", "One", AGENT)
    env = {**os.environ, "PM_DATA_DIR": str(store.root), "PYTHONPATH": str(ROOT / "src")}
    for _ in range(3):  # kill the process at an arbitrary moment, several times
        proc = subprocess.Popen([sys.executable, "-c", CHILD_WRITER, item["ref"]], env=env, stderr=subprocess.DEVNULL)
        time.sleep(0.6)
        proc.kill()
        proc.wait()
    files = list(store.ws.rglob("*.md"))
    assert files
    for f in files:
        rec = records.parse(f.read_text(encoding="utf-8"))  # every record file parses whole
        assert rec["id"]
    assert store.reindex_report()["unreadable"] == []


# ---------- locking (BUG-12) ----------
WORKER = """
import sys
from pm.store import Store
from pm.errors import Actor
s = Store()
a = Actor(sys.argv[2], 'agent', 'cli')
for i in range(6):
    s.item_log(sys.argv[1], '%s-%d' % (sys.argv[2], i), a)
"""


def test_parallel_writers_lose_no_update(store):
    store.project_new("demo", "Demo", AGENT)
    item = store.item_new("demo", "One", AGENT)
    env = {**os.environ, "PM_DATA_DIR": str(store.root), "PYTHONPATH": str(ROOT / "src")}
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, item["ref"], f"w{n}"], env=env) for n in range(5)]
    assert [p.wait() for p in procs] == [0] * 5
    body = store.find_item(item["ref"])["body"]
    for n in range(5):
        for i in range(6):
            assert f"w{n}: w{n}-{i}\n" in body + "\n", f"lost update w{n}-{i}"


def test_update_helper_holds_the_lock_across_read_and_write(store):
    store.project_new("demo", "Demo", AGENT)
    i = store.item_new("demo", "One", AGENT)
    out = store.update(i["ref"], lambda r: r.update(tags=["a"]), AGENT, "item.update")
    assert out["tags"] == ["a"] and store.find_item(i["ref"])["tags"] == ["a"]
    with pytest.raises(PMError) as e:
        store.update("pm:item/9999", lambda r: None, AGENT)
    assert e.value.code == "NOT_FOUND"


# ---------- ids never reused ----------
def test_ids_are_never_reused_after_trash_and_purge(store):
    from pm import lifecycle
    store.project_new("demo", "Demo", AGENT)
    first = store.item_new("demo", "One", AGENT)
    q1 = store.question_new("Why?", AGENT)
    lifecycle.trash_project(store, "demo", HUMAN, confirm="demo")
    store.project_new("other", "Other", AGENT)
    second = store.item_new("other", "Two", AGENT)
    assert int(second["id"]) == int(first["id"]) + 1
    entry = lifecycle.trash_entries(store)[0]
    lifecycle.trash_purge(store, entry["id"], HUMAN, confirm="demo")
    third = store.item_new("other", "Three", AGENT)
    assert int(third["id"]) == int(second["id"]) + 1
    assert store.question_new("Again?", AGENT)["id"] != q1["id"]


def test_lost_counter_file_restarts_above_every_used_id(store):
    store.project_new("demo", "Demo", AGENT)
    for n in range(3):
        store.item_new("demo", f"T{n}", AGENT)
    (store.ws / ".counters.json").write_text("{not json")
    assert store.item_new("demo", "Next", AGENT)["id"] == "0004"
    (store.ws / ".counters.json").unlink()
    assert store.item_new("demo", "After", AGENT)["id"] == "0005"


# ---------- index ----------
def test_index_rebuild_gives_identical_results_for_every_query(store):
    store.project_new("demo", "Demo", AGENT, module="software", project_type="autopilot")
    store.item_new("demo", "One", AGENT, tags=["x"])
    store.item_new("demo", "Two", AGENT)
    store.question_new("Why?", AGENT, project="demo")
    store.decision_new("Use files", "confirmed", AGENT, project="demo")
    store.note_new("Idea", AGENT, body="alpha beta", tags=["t"])
    snap = lambda: {t: store.query(t) for t in ("project", "item", "question", "decision", "note", "gate")}  # noqa: E731
    before = snap()
    for ext in ("", "-wal", "-shm"):
        Path(str(store.index_path) + ext).unlink(missing_ok=True)
    assert store.reindex() == sum(len(v) for v in before.values())
    assert snap() == before


def test_reindex_reports_unreadable_files_with_path_and_message(store):
    store.project_new("demo", "Demo", AGENT)
    bad = store.ws / "projects" / "demo" / "items" / "0099-broken.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("---\nid: [unclosed\n---\n")
    nofm = store.ws / "projects" / "demo" / "items" / "0098-no-type.md"
    nofm.write_text("---\ntitle: nothing else\n---\n")
    rep = store.reindex_report()
    paths = {u["path"]: u["message"] for u in rep["unreadable"]}
    assert set(paths) == {"projects/demo/items/0099-broken.md", "projects/demo/items/0098-no-type.md"}
    assert all(m for m in paths.values())
    assert [u["path"] for u in store.unreadable()] == sorted(paths)


def test_doctor_lists_unreadable_files(store, capsys, monkeypatch):
    from pm import cli
    store.project_new("demo", "Demo", AGENT)
    (store.ws / "projects" / "demo" / "bad.md").write_text("---\n: : :\n  - [\n---\n")
    assert cli.main(["doctor", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)["data"]
    assert out["ok"] is False and out["unreadable"][0]["path"] == "projects/demo/bad.md"
    assert "bad.md" in out["problems"][0]


def test_events_are_one_file_per_month(store):
    store.project_new("demo", "Demo", AGENT)
    files = [p.name for p in (store.root / "events").glob("*.jsonl")]
    assert len(files) == 1 and len(files[0]) == len("2026-12.jsonl")


# ---------- record kinds ----------
def test_decision_note_and_supersede(store):
    store.project_new("demo", "Demo", AGENT)
    d1 = store.decision_new("Use files", "provisional", AGENT, project="demo", space="solution")
    assert d1["id"] == "D-0001" and d1["label"] == "provisional"
    d2 = store.decision_new("Use files, final", "confirmed", HUMAN, project="demo", supersedes="D-0001")
    assert store.get(d1["ref"])["superseded_by"] == d2["ref"] and d2["supersedes"] == d1["ref"]
    with pytest.raises(PMError) as e:
        store.decision_new("Bad", "maybe", AGENT)
    assert e.value.code == "VALIDATION"
    with pytest.raises(PMError):
        store.decision_new("X", "confirmed", AGENT, supersedes="D-0777")
    n = store.note_new("Zettel", AGENT, body="Alpha Beta", tags=["a", "b"], space="problem")
    assert n["id"] == "N-0001" and len(n["zk_id"]) == 14
    assert [x["id"] for x in store.note_search("alpha")] == ["N-0001"]
    assert store.note_search("alpha", tags=["c"]) == [] and len(store.note_search("", tags=["a", "b"])) == 1


def test_artifact_is_stored_once_by_hash_and_verified(store):
    a = store.artifact_put(b"hello world\n", "../../etc/notes.txt", AGENT, tags=["x"], retention="ephemeral:30")
    b = store.artifact_put(b"hello world\n", "again.txt", AGENT)
    assert a["sha256"] == b["sha256"] and a["id"] != b["id"] and a["filename"] == "notes.txt" and a["media_type"] == "text/plain"
    assert len(list((store.root / "archive").rglob("[0-9a-f]" * 64))) == 1
    assert store.artifact_verify() == {"checked": 2, "corrupt": [], "missing": []}
    blob = store._blob_path(a["sha256"])
    blob.write_bytes(b"tampered")
    assert sorted(store.artifact_verify()["corrupt"]) == sorted([a["ref"], b["ref"]])
    with pytest.raises(PMError):
        store.artifact_put(b"x", "f.txt", AGENT, retention="forever")


def test_media_type_is_sniffed_from_content_not_name():
    assert sniff_media_type(b"\x89PNG\r\n\x1a\nrest") == "image/png"
    assert sniff_media_type(b"%PDF-1.7") == "application/pdf"
    assert sniff_media_type(b"plain words") == "text/plain"
    assert sniff_media_type(b"\xff\xfe\x00\x80\x81") == "application/octet-stream"


def test_prompt_dialogue_and_run_records(store):
    store.project_new("demo", "Demo", AGENT)
    item = store.item_new("demo", "One", AGENT)
    p = store.record_new("prompt", "Scope a feature", AGENT, purpose="scope", status="draft")
    t = store.record_new("dialogue", "Discovery chat", AGENT, project="demo", turns=[{"speaker": "a", "text": "hi"}])
    r = store.record_new("run", "Run one", AGENT, project="demo", agent="claude-code", item=item["ref"], prompt=p["ref"])
    assert (p["id"], t["id"], r["id"]) == ("P-0001", "T-0001", "R-0001") and r["status"] == "requested"
    with pytest.raises(PMError):
        store.record_new("run", "Bad run", AGENT, agent="x", item="pm:item/1", status="flying")
    with pytest.raises(PMError):
        store.record_new("prompt", "No purpose", AGENT)
    assert check_fields({"type": "item"}) == []


# ---------- lens, spec, thinking tools ----------
def test_mode_is_a_stored_preference(store):
    assert store.mode() == "contributor"
    store.set_mode("leader", AGENT)  # a lens, not a permission: any actor may set it
    assert Store().mode() == "leader" and set(MODES) == {"contributor", "leader"}
    with pytest.raises(PMError):
        store.set_mode("boss", AGENT)
    assert store.events(1)[0]["action"] == "mode.set"


def test_standard_ten_section_spec(store):
    from pm import lifecycle
    body = lifecycle.starting_body("Intro text.", outline=True)
    store.project_new("demo", "Demo", AGENT, body=body)
    spec = store.project_spec("demo")
    assert len(spec["sections"]) == 10 and spec["missing"] == []
    store.project_set("demo", {"body": "## 1. Purpose and mission\nWhy.\n\n## 3. Roadmap\n- [ ] a\n"}, HUMAN)
    spec = store.project_spec("demo")
    assert spec["missing"] == [2, 4, 5, 6, 7, 8, 9, 10] and spec["sections"][0]["text"] == "Why."
    assert spec_status("", ["a", "b"])["missing"] == [1, 2]


def test_thinking_tools_slot_is_filled_by_a_module_not_the_core(store):
    ids = {t["id"] for t in store.registry.thinking_tools()}
    assert {"problem_space", "solution_space", "modeling"} <= ids
    assert store.registry.thinking_tool("modeling")["steps"]
    store.project_new("demo", "Demo", AGENT)
    i = store.item_new("demo", "Frame it", AGENT, thinking_tool="problem_space", space="problem")
    assert i["thinking_tool"] == "problem_space"
    assert store.item_set(i["ref"], {"thinking_tool": "modeling"}, AGENT)["thinking_tool"] == "modeling"
    with pytest.raises(PMError):
        store.item_new("demo", "Bad", AGENT, thinking_tool="Not A Slug")


def test_project_fields_from_the_lifecycle_remain(store):
    p = store.project_new("demo", "Demo", AGENT, group="g")
    assert (p["hidden"], p["group"], p["system"], p["origin"]) == (False, "g", False, {"kind": "manual"})
    with pytest.raises(PMError):
        store.project_new("bad", "Bad", AGENT, autonomy="reckless")
