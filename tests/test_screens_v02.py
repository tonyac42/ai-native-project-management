"""TICKET-0052: the item page, Import review, Settings, Inbox and Approvals (S5, S6, S12, S10, S11)."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import AGENT, HUMAN, import_folder, make_ticket
from pm import importing
from pm.app import app

WEB = Path(__file__).parents[1] / "src" / "pm" / "web"
HOSTILE = '# Title\n<script>alert(1)</script>\n<img src=x onerror=alert(1)>\n[click](javascript:alert(1))\n- [ ] one\n- [x] two\n'


@pytest.fixture()
def client(store):
    store.project_new("alpha", "Alpha", HUMAN)
    return TestClient(app)


def bundle_line(rec: dict) -> str:
    import json
    return json.dumps(rec)


# ---------- item page ----------
def test_item_page_escapes_hostile_markdown(client, store):
    it = store.item_new("alpha", "Hostile", HUMAN, body=HOSTILE)
    html = client.get(f"/item/{it['ref']}").text
    assert "<script>alert" not in html and not re.search(r"<[a-z]+[^>]* onerror", html)
    assert "&lt;script&gt;" in html and "href=\"javascript" not in html


def test_item_page_shows_a_long_body_in_full(client, store):
    it = store.item_new("alpha", "Long", HUMAN, body="word " * 600 + "THE-END-MARK")
    assert "THE-END-MARK" in client.get(f"/item/{it['ref']}").text


def test_item_log_form_and_history(client, store):
    it = store.item_new("alpha", "Logged", HUMAN)
    r = client.post("/item/log", data={"ref": it["ref"], "text": "checked the cable", "next": f"/item/{it['ref']}"}, follow_redirects=True)
    assert r.status_code == 200 and "checked the cable" in r.text


def test_mirrored_item_is_read_only_but_ready_is_local(client, store, tickets):
    import_folder(store, tickets, allow_new=True)
    ref = next(r["ref"] for r in store.query("item") if r["source"] == "brain")
    html = client.get(f"/item/{ref}").text
    assert "ready in the brain" in html or "Not ready" in html
    before = store.get(ref)["x-brain"]
    assert client.post("/item/ready", data={"ref": ref, "value": "true", "next": ""}).status_code in (200, 303)
    after = store.get(ref)
    assert after["ready"] is True and after["x-brain"] == before
    forged = client.post("/item/set", data={"ref": ref, "field": "status", "value": "done"})
    assert forged.status_code == 403 and store.get(ref)["status"] != "done"


# ---------- import ----------
def one_item_bundle(title="Imported one") -> str:
    h = bundle_line({"pm_format": "1.0", "type": "bundle", "id": "b1", "source": "duet"})
    p = bundle_line({"pm_format": "1.0", "type": "project", "id": "imp-proj", "source": "duet", "slug": "imp-proj", "title": "Imp proj", "status": "active", "autonomy": "propose", "created": "2026-01-01", "updated": "2026-01-01"})
    i = bundle_line({"pm_format": "1.0", "type": "item", "id": "i-1", "source": "duet", "project": "imp-proj", "title": title, "kind": "task",
                     "status": "backlog", "ready": False, "created": "2026-01-01", "updated": "2026-01-01"})
    return "\n".join([h, p, i])


def test_import_page_empty_state_and_no_apply_button(client):
    html = client.get("/import").text
    assert "Nothing changes until you review the result and apply it." in html and "Apply" not in html.replace("Applying", "").replace("apply it", "")


def test_check_creates_nothing_then_apply_then_zero_changes(client, store):
    r = client.post("/import/check", data={"bundle": one_item_bundle()}, follow_redirects=True)
    plan_url = r.url.path
    assert "create 2" in r.text and "Apply 2 create, 0 update" in r.text
    assert store.query("item", project="imp-proj") == []
    assert client.post(plan_url + "/apply", follow_redirects=True).status_code == 200
    assert len(store.query("item", project="imp-proj")) == 1
    again = client.post("/import/check", data={"bundle": one_item_bundle()}, follow_redirects=True)
    assert "create 0 · update 0" in again.text
    assert "No import has been applied yet." not in client.get("/import/history").text


def test_invalid_record_means_no_apply_button(client, store):
    bad = one_item_bundle() + "\n" + bundle_line({"pm_format": "1.0", "type": "item", "id": "bad"})
    r = client.post("/import/check", data={"bundle": bad}, follow_redirects=True)
    assert "cannot be applied" in r.text and "/apply" not in r.text.split("Decide")[-1]


def test_empty_paste_rerenders_form_with_message(client):
    r = client.post("/import/check", data={"bundle": ""})
    assert r.status_code == 422 and "Paste a bundle" in r.text


def test_agent_apply_over_api_is_refused_and_web_apply_is_recorded(client, store):
    r = client.post("/import/check", data={"bundle": one_item_bundle()}, follow_redirects=True)
    pid = r.url.path.rsplit("/", 1)[1]
    assert client.post(f"/api/v1/import/plans/{pid}/apply").status_code == 403
    client.post(f"/import/plans/{pid}/apply")
    ev = [e for e in store.events(50) if e["action"] == "import.apply"]
    assert ev and ev[0]["via"] == "web"


def test_messy_name_blocks_apply_until_unsorted_is_chosen(client, store, tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0101", "Messy one", "Home / garden (2026)")
    pl = importing.build_ticket_plan(store, root, interactive=True)
    doc = importing.stage(store, pl, AGENT)
    page = client.get(f"/import/plans/{doc['id']}").text
    assert "disabled" in page and "Choose..." in page
    key = re.search(r'name="key-0" value="([^"]*)"', page).group(1)
    page2 = client.post(f"/import/plans/{doc['id']}/choices", data={"key-0": key, "choice-0": "unsorted"}, follow_redirects=True).text
    assert "Apply 2 create" in page2 and "disabled title" not in page2
    client.post(f"/import/plans/{doc['id']}/apply", data={"key-0": key, "choice-0": "unsorted"})
    assert store.query("item", project="unsorted")


def test_expired_or_unknown_plan(client):
    assert client.get("/import/plans/plan-nope").status_code == 404


# ---------- settings ----------
def test_settings_sample_load_and_remove(client, store):
    assert "Load sample data" in client.get("/settings").text
    client.post("/settings/sample/load")
    assert store.query("project", ) and "Remove sample data" in client.get("/settings").text
    client.post("/settings/sample/remove")
    assert "Load sample data" in client.get("/settings").text


def test_settings_rules_removal_and_rebuild_lists_broken_file(client, store):
    from pm import rules
    rules.set_alias(store, HUMAN, "Old Name", "alpha")
    assert "Old Name" in client.get("/settings").text
    client.post("/settings/rules/remove", data={"kind": "alias", "value": "Old Name", "source": "brain"})
    assert "Old Name" not in client.get("/settings").text
    f = next((store.root / "workspace").rglob("*.md"))
    f.write_text("---\n: : bad\n  - [\n---\n")
    client.post("/settings/reindex")
    page = client.get("/settings").text
    assert "unreadable" in page and f.name in page


# ---------- inbox and approvals ----------
def test_inbox_question_answer_is_human_only(client, store):
    q = store.question_new("Which cable?", AGENT, "alpha")
    assert "Which cable?" in client.get("/inbox").text
    assert client.post(f"/api/v1/questions/{q['id']}/answer", json={"answer": "blue"}).status_code == 403
    client.post(f"/inbox/{q['id']}/answer", data={"answer": "blue", "next": ""})
    assert store.get(f"pm:question/{q['id']}")["answer"] == "blue"
    assert "No open questions" in client.get("/inbox").text or "blue" in client.get("/inbox").text


def test_approvals_lists_gates_and_agent_cannot_approve(client, store):
    g = store.gate_request("alpha", "Check the scope", AGENT)
    assert "Check the scope" in client.get("/approvals").text
    assert client.post(f"/api/v1/gates/{g['id']}/approve", json={"reason": "x"}).status_code == 403
    client.post(f"/gate/{g['id']}/approve", data={"reason": "looks right"})
    assert store.get(f"pm:gate/{g['id']}")["status"] == "approved"


# ---------- style checks over the new templates ----------
NEW = ["item", "inbox", "approvals", "import", "import_plan", "import_history", "settings"]


@pytest.mark.parametrize("name", NEW)
def test_new_templates_follow_the_style_rules(name):
    t = (WEB / "templates" / f"{name}.html").read_text()
    assert "!" not in re.sub(r"\{#.*?#\}|!=|<!doctype", "", t, flags=re.S)
    assert "#000" not in t and "#fff" not in t.lower() and "cdn" not in t.lower() and "gradient" not in t
    assert not re.search("[\U0001F300-\U0001FAFF☀-➿]", t)


# ---------- CLI and API twins ----------
def test_question_and_gate_reason_twins(client, store, capsys):
    from pm import cli
    assert cli.main(["question", "add", "Which key?", "--project", "alpha"]) == 0
    qs = client.get("/api/v1/questions").json()["data"]
    assert qs and qs[0]["status"] == "open"
    assert cli.main(["question", "answer", "Q-0001", "C major", "--as-human", "--yes"]) == 0
    assert store.get("pm:question/Q-0001")["answer"] == "C major"
    g = store.gate_request("alpha", "Review", AGENT)
    assert cli.main(["gate", "approve", g["id"], "--reason", "fine", "--as-human", "--yes"]) == 0
    assert store.get(f"pm:gate/{g['id']}")["decision_reason"] == "fine"
