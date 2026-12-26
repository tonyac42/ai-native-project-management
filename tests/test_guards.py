"""TICKET-0031: the gates and guards. Agents are refused at human gates (exit 4), the storage guard (exit 7),
the unattested marker, claiming, autonomy levels and the core vocabulary test."""

import json
import re
from pathlib import Path

import pytest

from conftest import AGENT, HUMAN
from pm import api, cli, lifecycle, records
from pm.errors import Actor, PMError
from pm.kinds import is_unattested

SRC = Path(__file__).resolve().parent.parent / "src" / "pm"


def refused(fn, *a, **k) -> PMError:
    with pytest.raises(PMError) as e:
        fn(*a, **k)
    assert e.value.code == "GATE_HUMAN_ONLY" and e.value.exit_code == 4 and e.value.hint
    return e.value


def test_agent_refused_at_every_gate_and_nothing_is_written(store):
    store.project_new("demo", "Demo", AGENT)
    item = store.item_new("demo", "One", AGENT)
    events = len(store.events(1000))
    refused(store.item_set, item["ref"], {"ready": True}, AGENT)
    refused(store.item_set, item["ref"], {"status": "done"}, AGENT)
    refused(store.item_new, "demo", "Born done", AGENT, status="done")
    g = store.gate_request("demo", "Review", AGENT)
    refused(store.gate_decide, g["id"], True, AGENT)
    refused(store.gate_decide, g["id"], False, AGENT)
    q = store.question_new("Why?", AGENT)
    refused(store.question_answer, q["id"], "Because", AGENT)
    store.item_set(item["ref"], {"status": "review"}, AGENT)  # allowed
    assert store.find_item(item["ref"])["ready"] is False and store.find_item(item["ref"])["status"] == "review"
    assert store.get(g["ref"])["status"] == "pending" and store.get(q["ref"])["status"] == "open"
    assert len(store.events(1000)) == events + 3  # gate request, question, review move: every refusal wrote nothing


def test_refused_set_writes_nothing(store):
    store.project_new("demo", "Demo", AGENT)
    item = store.item_new("demo", "One", AGENT)
    events, file_bytes = len(store.events(1000)), next(store.ws.rglob("0001-*.md")).read_bytes()
    refused(store.item_set, item["ref"], {"ready": True, "title": "Changed too"}, AGENT)
    assert len(store.events(1000)) == events
    assert next(store.ws.rglob("0001-*.md")).read_bytes() == file_bytes


def test_agent_cannot_apply_import_or_purge(store, tmp_path):
    from pm import interchange
    store.project_new("demo", "Demo", AGENT)
    pl = interchange.plan(store, [{**interchange.example("item"), "id": "9", "project": "demo"}])
    refused(interchange.apply, store, pl, AGENT, "test")
    lifecycle.trash_project(store, "demo", HUMAN, confirm="demo")
    entry = lifecycle.trash_entries(store)[0]
    refused(lifecycle.trash_purge, store, entry["id"], AGENT, confirm="demo")
    assert lifecycle.trash_entries(store)


def test_cli_exit_4_for_agent_gates_and_human_path_works(store, capsys):
    assert cli.main(["project", "new", "demo", "--json"]) == 0
    assert cli.main(["item", "add", "--project", "demo", "--title", "T", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["item", "move", "0001", "done", "--json"]) == 4
    assert cli.main(["gate", "request", "--project", "demo", "--title", "Look", "--json"]) == 0
    assert cli.main(["gate", "approve", "G-0001", "--json"]) == 4
    assert cli.main(["item", "set", "0001", "ready=true", "--json"]) == 4
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["error"]["code"] == "GATE_HUMAN_ONLY"
    assert cli.main(["item", "set", "0001", "ready=true", "--as-human", "--yes", "--json"]) == 0


def test_api_refuses_agent_gates_with_403(store):
    from fastapi.testclient import TestClient
    from pm.app import app
    c = TestClient(app)
    c.post("/api/v1/projects", json={"slug": "demo", "title": "Demo"})
    r = c.post("/api/v1/items", json={"project": "demo", "title": "T", "ready": True})
    assert r.status_code == 403
    r = c.post("/api/v1/items", json={"project": "demo", "title": "T"})
    assert r.status_code == 200 and r.json()["data"]["ready"] is False
    assert c.patch(f"/api/v1/items/{r.json()['data']['ref']}", json={"status": "done"}).status_code == 403


# ---------- storage guard ----------
def test_startup_refuses_without_sentinel_exit_7(store, monkeypatch, capsys):
    monkeypatch.setenv("PM_REQUIRE_SENTINEL", "1")
    (store.root / ".pm-sentinel").unlink()
    assert cli.main(["serve", "--json"]) == 7
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "STORAGE_GUARD"
    capsys.readouterr()
    assert cli.main(["item", "add", "--project", "x", "--title", "T", "--json"]) == 7
    from fastapi.testclient import TestClient
    from pm.app import app
    api.reset_store()
    assert TestClient(app).get("/api/v1/healthz").status_code == 503


def test_writes_refused_without_sentinel_leave_no_files(store, monkeypatch):
    store.project_new("demo", "Demo", AGENT)
    monkeypatch.setenv("PM_REQUIRE_SENTINEL", "1")
    (store.root / ".pm-sentinel").unlink()
    n = len(list(store.ws.rglob("*")))
    with pytest.raises(PMError) as e:
        store.item_new("demo", "One", AGENT)
    assert e.value.exit_code == 7 and len(list(store.ws.rglob("*"))) == n


# ---------- unattested marker ----------
def test_hand_edited_ready_is_marked_unattested_until_a_human_confirms(store):
    store.project_new("demo", "Demo", AGENT)
    item = store.item_new("demo", "One", AGENT)
    assert store.unattested() == []
    f = next(store.ws.rglob("0001-*.md"))
    rec = records.parse(f.read_text())
    rec["ready"] = True  # an out-of-band file edit
    f.write_text(records.dump(rec))
    store.reindex()
    marks = store.unattested()
    assert [m["ref"] for m in marks] == [item["ref"]]
    refused(store.attest, item["ref"], AGENT)
    store.attest(item["ref"], HUMAN)
    assert store.unattested() == []


def test_cli_human_ready_and_gate_decisions_are_unattested_but_web_is_attested(store):
    store.project_new("demo", "Demo", AGENT)
    a = store.item_new("demo", "A", AGENT)
    b = store.item_new("demo", "B", AGENT)
    store.item_set(a["ref"], {"ready": True}, HUMAN)  # HUMAN in conftest acts through the web
    store.item_set(b["ref"], {"ready": True}, Actor("tester", "human", "cli"))
    assert [m["ref"] for m in store.unattested()] == [b["ref"]]
    assert not is_unattested(store.find_item(a["ref"])) and is_unattested(store.find_item(b["ref"]))


# ---------- claim ----------
def test_claim_rules(store):
    store.project_new("demo", "Demo", AGENT)
    i = store.item_new("demo", "One", AGENT)
    with pytest.raises(PMError) as e:
        store.item_claim(i["ref"], AGENT)
    assert e.value.code == "CONFLICT" and "not ready" in e.value.message
    store.item_set(i["ref"], {"ready": True}, HUMAN)
    store.item_set(i["ref"], {"blocked": True}, HUMAN)
    with pytest.raises(PMError):
        store.item_claim(i["ref"], AGENT)
    store.item_set(i["ref"], {"blocked": False, "human-required": True}, HUMAN)
    with pytest.raises(PMError):
        store.item_claim(i["ref"], AGENT)
    store.item_set(i["ref"], {"human-required": False}, HUMAN)
    c = store.item_claim(i["ref"], AGENT)
    assert c["assignee"] == AGENT.name and c["status"] == "in-progress"
    assert store.events(1)[0]["action"] == "item.claim" and store.events(1)[0]["actor"] == AGENT.name
    with pytest.raises(PMError):  # a second claimer loses
        store.item_claim(i["ref"], HUMAN)


def test_claim_through_cli_and_api(store, capsys):
    from fastapi.testclient import TestClient
    from pm.app import app
    store.project_new("demo", "Demo", AGENT)
    i = store.item_new("demo", "One", AGENT)
    store.item_set(i["ref"], {"ready": True}, HUMAN)
    assert cli.main(["item", "claim", "0001", "--actor", "bot", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["assignee"] == "bot"
    j = store.item_new("demo", "Two", AGENT)
    store.item_set(j["ref"], {"ready": True}, HUMAN)
    r = TestClient(app).post(f"/api/v1/items/{j['ref']}/claim", headers={"x-pm-actor": "svc"})
    assert r.status_code == 200 and r.json()["data"]["assignee"] == "svc"


def test_mode_cli_and_api(store, capsys):
    from fastapi.testclient import TestClient
    from pm.app import app
    assert cli.main(["mode", "--json"]) == 0 and json.loads(capsys.readouterr().out)["data"]["mode"] == "contributor"
    assert cli.main(["mode", "leader", "--json"]) == 0
    capsys.readouterr()
    assert TestClient(app).get("/api/v1/mode").json()["data"]["mode"] == "leader"
    assert TestClient(app).put("/api/v1/mode", json={"mode": "nope"}).status_code == 400


# ---------- autonomy ----------
def test_autonomy_advise_lets_agents_read_and_comment_only(store):
    store.project_new("demo", "Demo", HUMAN)
    i = store.item_new("demo", "One", HUMAN)
    store.project_set("demo", {"autonomy": "advise"}, HUMAN)
    refused(store.item_new, "demo", "Agent item", AGENT)
    refused(store.item_set, i["ref"], {"status": "review"}, AGENT)
    store.item_log(i["ref"], "a comment", AGENT)
    assert "a comment" in store.find_item(i["ref"])["body"]
    store.project_set("demo", {"autonomy": "propose"}, HUMAN)
    assert store.item_new("demo", "Agent item", AGENT)["ready"] is False


# ---------- vocabulary ----------
SOFTWARE_WORDS = ["software", "repository", "pull request", "code review", "deploy", "lint", "autopilot"]
DISCIPLINES = ["learning", "writing"]
# "merge" and "commit" are lifecycle verbs of the core (project merge) or common English; "build" is common English.
# The test checks source, schemas and templates, with comments describing the code left in.


def module_ids(store) -> list[str]:
    return sorted(store.registry.modules)


def core_text_files():
    for p in SRC.rglob("*"):
        if p.is_file() and p.suffix in (".py", ".json", ".html", ".css") and "__pycache__" not in p.parts and "samples" not in p.parts:
            yield p


def test_core_vocabulary_has_no_software_words_or_module_names(store):
    banned = SOFTWARE_WORDS + DISCIPLINES + [m for m in module_ids(store) if m != "thinking"]
    hits = []
    for p in core_text_files():
        text = p.read_text(encoding="utf-8").lower()
        for w in banned:
            if re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", text):
                hits.append(f"{p.relative_to(SRC)}: {w}")
    assert not hits, hits


def test_thinking_tool_names_live_in_the_module_only():
    for p in core_text_files():
        text = p.read_text(encoding="utf-8").lower()
        assert "neuro" not in text and "nlp" not in text, p.name
