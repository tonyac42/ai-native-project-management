import json
import pathlib
import re

import pytest
from fastapi.testclient import TestClient

from pm import cli
from pm.app import app

ROOT = pathlib.Path(__file__).parents[1]
WEB = ROOT / "src" / "pm" / "web"


@pytest.fixture()
def client(store):
    return TestClient(app)


def test_health_and_projects_api(client):
    assert client.get("/healthz").json()["ok"] is True
    assert client.get("/api/v1/healthz").status_code == 200
    r = client.post("/api/v1/projects", json={"slug": "demo", "title": "Demo", "module": "software", "project_type": "autopilot"})
    assert r.status_code == 200 and r.json()["data"]["stage"] == "planning"
    assert [p["id"] for p in client.get("/api/v1/projects").json()["data"]] == ["demo"]


def test_api_items_and_gate_refusals(client):
    client.post("/api/v1/projects", json={"slug": "demo", "title": "Demo", "module": "software", "project_type": "autopilot"})
    r = client.post("/api/v1/items", json={"project": "demo", "title": "A", "ready": True})
    assert r.status_code == 403 and r.json()["error"]["code"] == "GATE_HUMAN_ONLY"
    r = client.post("/api/v1/items", json={"project": "demo", "title": "A"}, headers={"x-pm-actor": "bot"})
    ref = r.json()["data"]["ref"]
    assert r.json()["data"]["ready"] is False
    assert client.patch(f"/api/v1/items/{ref}", json={"ready": True}).status_code == 403
    assert client.patch(f"/api/v1/items/{ref}", json={"status": "review"}).json()["data"]["status"] == "review"
    assert client.post(f"/api/v1/items/{ref}/log", json={"text": "checked"}, headers={"x-pm-actor": "bot"}).json()["data"]["body"].count("bot") == 1
    g = client.post("/api/v1/projects/demo/stage/next").json()["data"]["gate"]
    assert client.post(f"/api/v1/gates/{g['id']}/approve").status_code == 403
    assert client.get("/api/v1/items/pm:item/0001").json()["data"]["title"] == "A"
    assert client.get("/api/v1/items/nope").status_code == 404


def test_api_import_dry_run_then_agent_apply_refused(client):
    bundle = (ROOT / "fixtures" / "sample-learning.pm-bundle.jsonl").read_text()
    r = client.post("/api/v1/import", content=bundle).json()["data"]
    assert r["counts"]["create"] == 5 and r["applied"] is None
    assert client.post("/api/v1/import?apply=true", content=bundle).status_code == 403
    assert client.get("/api/v1/projects").json()["data"] == []


def test_ui_pages_and_human_actions(client):
    bundle = (ROOT / "fixtures" / "sample-learning.pm-bundle.jsonl").read_text()
    r = client.post("/interchange", data={"bundle": bundle, "action": "apply"})
    assert r.status_code == 200 and "create 5" in r.text
    for path in ("/", "/project/sample-learning", "/interchange", "/reference", "/export/sample-learning.jsonl"):
        assert client.get(path).status_code == 200, path
    page = client.get("/project/sample-learning").text
    assert "Learning module" in page and "Phases" in page and "Human-review gates" in page
    ref = "sample:item/s-3"
    client.post("/item/set", data={"ref": ref, "field": "ready", "value": "true"})
    assert client.get("/api/v1/items/" + ref).json()["data"]["ready"] is True  # a web session is a human
    client.post("/project/sample-learning/stage")
    assert client.get("/api/v1/gates").json()["data"] == []  # survey phase has no gate
    assert "/api/v1/items" in client.get("/reference").text


def test_every_screen_has_the_seven_house_toggle(client):
    houses = ["Console", "Cartotheca", "Apothecary", "Scriptorium", "Regatta", "Belvedere", "Fitzgerald"]
    for path in ("/", "/interchange", "/reference"):
        html = client.get(path).text
        for h in houses:
            assert f'>{h}</button>' in html, (path, h)
        assert 'class="rocker"' in html and "houses.js" in html


def test_style_rules():
    css = (WEB / "static" / "style.css").read_text()
    assert not re.search(r"#(000|fff)\b|#000000|#ffffff|gradient\(", css, re.I), "no pure black or white, no gradients"
    for house in ("console", "cartotheca", "apothecary", "scriptorium", "regatta", "belvedere", "fitzgerald"):
        assert f'[data-house="{house}"]' in css
    blob = css + (WEB / "static" / "houses.js").read_text()
    for t in (WEB / "templates").glob("*.html"):
        blob += t.read_text()
    assert not re.search(r"https?://(?!example\.invalid)", blob), "no CDN or external URLs"
    assert not re.search("[\U0001F300-\U0001FAFF]", blob), "no emoji"
    for t in (WEB / "templates").glob("*.html"):
        visible = re.sub(r"\{[{%].*?[}%]\}|<!doctype html>|<[^>]+>|<pre>.*?</pre>", "", t.read_text(), flags=re.S)
        assert "!" not in visible, f"exclamation mark in copy: {t.name}"
    assert not re.search(r"unlock|supercharge|seamless", blob, re.I)


def test_cli_json_envelope_and_exit_codes(store, capsys, monkeypatch):
    assert cli.main(["project", "new", "demo", "--title", "Demo", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["data"]["id"] == "demo"
    assert cli.main(["item", "add", "--project", "demo", "--title", "T", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["item", "set", "0001", "ready=true", "--json"]) == 4
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "GATE_HUMAN_ONLY"
    assert cli.main(["item", "show", "9999", "--json"]) == 5
    capsys.readouterr()
    assert cli.main(["item", "set", "0001", "ready=true", "--as-human", "--yes", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["schema", "print", "item", "--json"]) == 0
    assert cli.main(["import", str(ROOT / "fixtures" / "sample-learning.pm-bundle.jsonl"), "--json", "--summary"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["data"]["counts"]["create"] == 5
    assert cli.main(["import", str(ROOT / "fixtures" / "sample-learning.pm-bundle.jsonl"), "--apply", "--json"]) == 4
