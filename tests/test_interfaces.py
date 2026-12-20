import json
import pathlib
import re

import pytest
from fastapi.testclient import TestClient

from pm import cli
from pm.app import app

ROOT = pathlib.Path(__file__).parents[1]
SAMPLE = ROOT / "src" / "pm" / "samples" / "sample-skill.pm-bundle.jsonl"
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
    bundle = (SAMPLE).read_text()
    r = client.post("/api/v1/import", content=bundle).json()["data"]
    assert r["counts"]["create"] == 5 and r["applied"] is None
    assert client.post("/api/v1/import?apply=true", content=bundle).status_code == 403
    assert client.get("/api/v1/projects").json()["data"] == []


def test_ui_pages_and_human_actions(client):
    bundle = (SAMPLE).read_text()
    r = client.post("/import/check", data={"bundle": bundle}, follow_redirects=True)
    assert r.status_code == 200 and "create 5" in r.text
    plan_url = str(r.url.path)
    assert client.post(plan_url + "/apply", follow_redirects=True).status_code == 200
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
    assert cli.main(["import", str(SAMPLE), "--json", "--summary"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["data"]["counts"]["create"] == 5
    assert cli.main(["import", str(SAMPLE), "--apply", "--json"]) == 4


# ---------- TICKET-0048: header display bug (BUG-1) ----------
DICT_METHODS = ("items", "keys", "values", "get", "update", "pop", "copy", "clear", "setdefault", "popitem")
# A dot-access of a dict method name that is not a call. Jinja resolves `x.items` to the dict method
# before it tries the key, so a template must use x["items"] or a view model instead.
_DOT_ACCESS = re.compile(r"\.\s*(" + "|".join(DICT_METHODS) + r")\b(?!\s*\()")


def lint_template_text(text: str) -> list[str]:
    """Return the dict-method dot-accesses found inside Jinja expressions and statements."""
    hits = []
    for block in re.findall(r"\{\{.*?\}\}|\{%.*?%\}", text, flags=re.S):
        hits += [m.group(0) for m in _DOT_ACCESS.finditer(block)]
    return hits


def test_template_lint_catches_the_old_header_and_allows_method_calls():
    assert lint_template_text("<b>{{ status.items }}</b>")
    assert lint_template_text("{{ p . keys }}") and lint_template_text("{% if x.get %}{% endif %}")
    assert not lint_template_text("{% for k, v in loop_data.items() %}{% endfor %}")
    assert not lint_template_text('{{ status["items"] }}{{ header.open_items }}')
    for name in DICT_METHODS:
        assert lint_template_text("{{ d." + name + " }}"), name


def test_templates_do_not_dot_access_dict_methods():
    files = sorted((WEB / "templates").glob("*.html"))
    assert files
    bad = {f.name: lint_template_text(f.read_text()) for f in files}
    assert not {k: v for k, v in bad.items() if v}, "use subscript access or a view model: " + str(bad)


def _header_text(html: str) -> str:
    m = re.search(r'<ul class="annunciator".*?</ul>', html, re.S)
    assert m, "annunciator missing"
    return m.group(0)


def test_header_has_no_method_repr_on_pages_and_error_pages(client):
    for path in ("/", "/nope-not-a-page", "/project/ghost", "/reference"):
        r = client.get(path)
        assert "built-in method" not in r.text, path
        assert "&lt;built-in" not in r.text and "dict object" not in r.text, path
        for label in ("Projects", "Open items", "Gates pending", "Autonomy", "Storage"):
            assert label in _header_text(r.text), (path, label)
    assert client.get("/project/ghost").status_code == 404


def test_header_open_items_equals_items_not_done_or_dropped(client, store):
    from conftest import HUMAN
    store.project_new("demo", "Demo", HUMAN)
    refs = [store.item_new("demo", f"Item {n}", HUMAN)["ref"] for n in range(5)]
    store.item_set(refs[0], {"status": "done"}, HUMAN)
    store.item_set(refs[1], {"status": "dropped"}, HUMAN)
    store.item_set(refs[2], {"status": "review"}, HUMAN)
    for path in ("/", "/nope-not-a-page"):
        assert re.search(r"Open items <b>3</b>", _header_text(client.get(path).text)), path
    assert client.get("/api/v1/status").json()["data"]["items"] == 5  # the API keeps its `items` field
