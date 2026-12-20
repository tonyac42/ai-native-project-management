"""TICKET-0051: web hardening for a deployment behind a TLS-terminating reverse proxy (draft review BUG-9, BUG-10, BUG-11).

The browser's Origin is https://<public host> while the app sees plain http, so the checks compare host and port only."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from conftest import HUMAN
from pm import hardening
from pm.app import app

ROOT = Path(__file__).parents[1]
EVIL = {"Origin": "https://evil.example"}
PROXY = {"Host": "pm-app:8080", "X-Forwarded-Host": "pm.example.com", "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"}


@pytest.fixture()
def client(store, monkeypatch):
    for v in ("PM_ALLOWED_ORIGINS", "PM_PROXY_IDENTITY", "PM_PROXY_KEY", "PM_PROXY_KEY_HEADER", "PM_PROXY_USER_HEADER",
              "PM_PROXY_GROUPS_HEADER", "PM_REQUIRED_GROUP"):
        monkeypatch.delenv(v, raising=False)
    store.project_new("alpha", "Alpha", HUMAN)
    store.item_new("alpha", "An item", HUMAN)
    return TestClient(app)


def state(store) -> tuple:
    """Everything a request could change: record count, event count, and the rules file."""
    return (len(store.query("project")), len(store.query("item")), len(store.events(10000)), (store.root / "config").exists())


def non_get_routes() -> list[tuple[str, str]]:
    """Every state-changing route, read from the OpenAPI document (it lists routes of nested routers too)."""
    out = []
    for path, ops in app.openapi()["paths"].items():
        for m in ops:
            if m.upper() not in ("GET", "HEAD", "OPTIONS"):
                out.append((m.upper(), re.sub(r"\{[^}]+\}", "x", path)))
    return sorted(set(out))


# ---------- same-origin check ----------
def test_every_non_get_route_is_refused_with_a_foreign_origin_and_changes_nothing(client, store):
    routes = non_get_routes()
    assert len(routes) > 30 and ("POST", "/item/set") in routes and ("POST", "/gate/x/x") in routes  # the list is the real route table
    assert ("POST", "/api/v1/projects") in routes and ("PATCH", "/api/v1/items/x") in routes
    before = state(store)
    for method, path in routes:
        r = client.request(method, path, headers=EVIL, data={"title": "x"}, follow_redirects=False)
        assert r.status_code == 403, (method, path, r.status_code)
    assert state(store) == before


def test_the_apps_own_origin_is_accepted_and_a_form_post_succeeds(client, store):
    r = client.post("/projects/new", data={"title": "Made from the page"}, headers={"Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303 and store.project("made-from-the-page")["title"] == "Made from the page"


def test_requests_with_no_origin_and_no_fetch_metadata_pass_so_cli_scripts_and_old_tests_keep_working(client, store):
    r = client.post("/projects/new", data={"title": "From a script"}, follow_redirects=False)
    assert r.status_code == 303
    assert client.post("/api/v1/projects", json={"slug": "viaapi", "title": "Via API"}).status_code == 200


def test_behind_the_proxy_the_forwarded_host_is_accepted_and_scheme_is_not_compared(client, store):
    ok = client.post("/projects/new", data={"title": "Via proxy"}, headers={**PROXY, "Origin": "https://pm.example.com"}, follow_redirects=False)
    assert ok.status_code == 303
    first = client.post("/projects/new", data={"title": "Two values"}, follow_redirects=False,
                        headers={**PROXY, "X-Forwarded-Host": "pm.example.com, pm-app:8080", "Origin": "https://pm.example.com"})
    assert first.status_code == 303  # the first value of the forwarded host is used
    bad = client.post("/projects/new", data={"title": "Foreign"}, headers={**PROXY, "Origin": "https://evil.example"}, follow_redirects=False)
    assert bad.status_code == 403 and "Foreign" not in {p["title"] for p in store.query("project")}
    odd = client.post("/projects/new", data={"title": "Other port"}, headers={**PROXY, "Origin": "https://pm.example.com:8443"}, follow_redirects=False)
    assert odd.status_code == 403  # a different port is a different place
    dflt = client.post("/projects/new", data={"title": "Explicit default port"}, headers={**PROXY, "Origin": "https://pm.example.com:443"}, follow_redirects=False)
    assert dflt.status_code == 303  # default ports are normalised away


def test_a_proxy_that_passes_the_original_host_header_works_with_no_forwarded_host(client):
    r = client.post("/projects/new", data={"title": "Host passthrough"}, follow_redirects=False,
                    headers={"Host": "pm.example.com", "Origin": "https://pm.example.com"})
    assert r.status_code == 303


def test_loopback_preview_works_with_the_port_in_host_and_origin(client):
    r = client.post("/projects/new", data={"title": "Loopback"}, follow_redirects=False,
                    headers={"Host": "127.0.0.1:8095", "Origin": "http://127.0.0.1:8095"})
    assert r.status_code == 303
    r = client.post("/projects/new", data={"title": "Loopback two"}, follow_redirects=False,
                    headers={"Host": "127.0.0.1:8095", "Origin": "http://127.0.0.1:9999"})
    assert r.status_code == 403


def test_origin_null_is_refused_and_so_is_cross_site_fetch_metadata_without_an_origin(client, store):
    before = state(store)
    assert client.post("/projects/new", data={"title": "x"}, headers={"Origin": "null"}, follow_redirects=False).status_code == 403
    assert client.post("/projects/new", data={"title": "x"}, headers={"Sec-Fetch-Site": "cross-site"}, follow_redirects=False).status_code == 403
    assert client.post("/projects/new", data={"title": "x"}, headers={"Origin": ""}, follow_redirects=False).status_code == 403
    assert state(store) == before
    for site in ("same-origin", "none", "same-site"):
        r = client.post("/projects/new", data={"title": f"Fetch {site}"}, headers={"Sec-Fetch-Site": site}, follow_redirects=False)
        assert r.status_code == 303, site


def test_get_head_and_options_are_never_refused_by_the_origin_check(client):
    for path in ("/", "/projects", "/healthz", "/api/v1/status"):
        assert client.get(path, headers=EVIL).status_code == 200, path
    assert client.head("/healthz", headers=EVIL).status_code != 403
    assert client.options("/", headers=EVIL).status_code != 403
    assert client.get("/", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


def test_the_refusal_is_a_shared_error_page_for_the_web_and_a_json_envelope_for_the_api(client):
    web = client.post("/projects/new", data={"title": "x"}, headers=EVIL)
    assert web.status_code == 403 and 'class="rocker"' in web.text and "did not come from this site" in web.text and "PM_ALLOWED_ORIGINS" in web.text
    api = client.post("/api/v1/projects", json={"slug": "zzz", "title": "z"}, headers=EVIL)
    assert api.status_code == 403 and api.json()["error"]["code"] == "FORBIDDEN"


def test_allowed_origins_env_adds_origins_and_is_not_required(client, monkeypatch):
    headers = {"Origin": "https://pm.other.example"}
    assert client.post("/projects/new", data={"title": "x"}, headers=headers, follow_redirects=False).status_code == 403
    monkeypatch.setenv("PM_ALLOWED_ORIGINS", "https://pm.other.example, https://second.example:8443")
    assert client.post("/projects/new", data={"title": "Added origin"}, headers=headers, follow_redirects=False).status_code == 303
    r = client.post("/projects/new", data={"title": "Second"}, headers={"Origin": "https://second.example:8443"}, follow_redirects=False)
    assert r.status_code == 303
    monkeypatch.setenv("PM_ALLOWED_ORIGINS", "not a url,,")
    assert client.post("/projects/new", data={"title": "x"}, headers=headers, follow_redirects=False).status_code == 403  # junk entries are ignored


def test_origin_parsing_helpers():
    assert hardening.origin_parts("https://Pm.Example.com") == ("pm.example.com", None)
    assert hardening.origin_parts("http://pm.example.com:80") == ("pm.example.com", None)
    assert hardening.origin_parts("http://127.0.0.1:8095") == ("127.0.0.1", 8095)
    assert hardening.origin_parts("http://[::1]:8080") == ("::1", 8080)
    for junk in ("null", "", "ftp://x", "pm.example.com", "https://", "http://host:notaport"):
        assert hardening.origin_parts(junk) is None, junk
    h = Headers({"host": "pm-app:8080", "x-forwarded-host": "pm.example.com, other"})
    assert hardening.accepted_origins(h) == {("pm-app", 8080), ("pm.example.com", None)}


# ---------- validated redirects ----------
def test_a_hostile_next_and_no_referer_stays_on_the_site(client, store):
    gate = store.gate_request("alpha", "Review", HUMAN)
    for hostile in ("https://evil.example/", "//evil.example/x", "/\\evil.example", "javascript:alert(1)", "evil.example", "/ok\r\nX-Injected: 1"):
        r = client.post("/project/alpha/stage", data={"next": hostile}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/project/alpha", hostile
    r = client.post("/item/set", data={"ref": "pm:item/0001", "field": "priority", "value": "P1", "next": "https://evil.example/"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/project/alpha"
    r = client.post(f"/gate/{gate['id']}/approve", data={"next": "//evil.example"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/project/alpha"


def test_a_good_next_is_used_and_the_referer_header_is_ignored(client, store):
    r = client.post("/item/set", data={"ref": "pm:item/0001", "field": "priority", "value": "P1", "next": "/projects"},
                    headers={"Referer": "https://evil.example/page"}, follow_redirects=False)
    assert r.headers["location"] == "/projects"
    r = client.post("/item/set", data={"ref": "pm:item/0001", "field": "priority", "value": "P2"},
                    headers={"Referer": "https://evil.example/page"}, follow_redirects=False)
    assert r.headers["location"] == "/project/alpha"  # no next: an explicit local fallback, never the Referer
    assert not re.search(r'headers\.get\(["\']referer', (ROOT / "src" / "pm" / "ui.py").read_text(), re.I)


def test_forms_carry_the_page_path_as_next(client, store):
    html = client.get("/project/alpha").text
    assert 'name="next" value="/project/alpha"' in html


# ---------- actor from the proxy ----------
def last_event(store, action):
    return next(e for e in store.events(50) if e["action"] == action)


def test_the_proxy_user_header_names_the_actor_class_human_via_web(client, store):
    client.post("/project/alpha/log", data={"text": "a note"}, headers={"X-authentik-username": "alice"})
    e = last_event(store, "project.log")
    assert (e["actor"], e["class"], e["via"]) == ("alice", "human", "web")
    client.post("/project/alpha/log", data={"text": "again"})
    e = last_event(store, "project.log")
    assert (e["actor"], e["class"], e["via"]) == ("human", "human", "web")  # no header: the old constant


def test_the_proxy_user_header_is_sanitised(client, store):
    cases = {"Alice Smith<script>": "AliceSmithscript", "bob@example.org": "bob@example.org", "a" * 90: "a" * 40,
             "x.y_z-1": "x.y_z-1", "<>!!  ": "human"}
    for sent, want in cases.items():
        client.post("/project/alpha/log", data={"text": "n"}, headers={"X-authentik-username": sent})
        assert last_event(store, "project.log")["actor"] == want, sent
    assert hardening.sanitise_name("név\x00x") == "nvx" and hardening.sanitise_name(None) is None


def test_the_attribution_header_never_decides_access_when_the_mode_is_off(client, store):
    r = client.post("/project/alpha/log", data={"text": "no header at all"}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/project/alpha/log", data={"text": "a header"}, headers={"X-authentik-username": "mallory"}, follow_redirects=False)
    assert r.status_code == 303  # attribution only: any name is accepted, nothing is granted or denied
    r = client.post("/project/alpha/log", data={"text": "spoofed key"}, headers={"X-PM-Proxy-Key": "wrong"}, follow_redirects=False)
    assert r.status_code == 303


def test_a_gate_approved_through_the_proxy_records_the_proxy_user(client, store):
    gate = store.gate_request("alpha", "Review", HUMAN)
    client.post(f"/gate/{gate['id']}/approve", headers={"X-authentik-username": "carol"})
    got = store.get(f"pm:gate/{gate['id']}")
    assert got["decided_by"] == "carol" and last_event(store, "gate.approve")["actor"] == "carol"


def test_the_user_header_name_is_configurable(client, store, monkeypatch):
    monkeypatch.setenv("PM_PROXY_USER_HEADER", "X-Forwarded-User")
    client.post("/project/alpha/log", data={"text": "n"}, headers={"X-Forwarded-User": "dave", "X-authentik-username": "ignored"})
    assert last_event(store, "project.log")["actor"] == "dave"


def test_the_json_api_is_unaffected_by_the_user_header(client, store):
    client.post("/api/v1/projects", json={"slug": "viaapi", "title": "x"}, headers={"X-authentik-username": "alice"})
    e = last_event(store, "project.create")
    assert (e["actor"], e["class"], e["via"]) == ("api-agent", "agent", "api")  # the API is always an agent


# ---------- proxy identity mode ----------
STRICT = {"X-authentik-username": "alice", "X-PM-Proxy-Key": "s3cret-placeholder", "X-authentik-groups": "staff|private"}


@pytest.fixture()
def strict(monkeypatch):
    monkeypatch.setenv("PM_PROXY_IDENTITY", "strict")
    monkeypatch.setenv("PM_PROXY_KEY", "s3cret-placeholder")


def test_strict_mode_refuses_web_actions_without_the_shared_secret_and_changes_nothing(client, store, strict):
    gate = store.gate_request("alpha", "Review", HUMAN)
    before = state(store)
    for hdrs in ({}, {"X-authentik-username": "alice"}, {"X-authentik-username": "alice", "X-PM-Proxy-Key": "wrong"},
                 {"X-PM-Proxy-Key": "s3cret-placeholder"}):
        r = client.post(f"/gate/{gate['id']}/approve", headers=hdrs, follow_redirects=False)
        assert r.status_code == 403, hdrs
    assert state(store) == before and store.get(f"pm:gate/{gate['id']}")["status"] == "pending"
    r = client.post(f"/gate/{gate['id']}/approve", headers=STRICT, follow_redirects=False)
    assert r.status_code == 303 and store.get(f"pm:gate/{gate['id']}")["decided_by"] == "alice"


def test_strict_mode_leaves_reads_and_the_health_check_alone(client, strict):
    for path in ("/", "/projects", "/healthz", "/api/v1/status", "/reference"):
        assert client.get(path).status_code == 200, path


def test_strict_mode_can_require_a_group_and_fails_closed_without_a_key(client, store, strict, monkeypatch):
    monkeypatch.setenv("PM_REQUIRED_GROUP", "private")
    assert client.post("/project/alpha/log", data={"text": "ok"}, headers=STRICT, follow_redirects=False).status_code == 303
    no_group = {**STRICT, "X-authentik-groups": "staff|other"}
    r = client.post("/project/alpha/log", data={"text": "no"}, headers=no_group, follow_redirects=False)
    assert r.status_code == 403 and "group" in r.text
    assert client.post("/project/alpha/log", data={"text": "no"}, headers={k: v for k, v in STRICT.items() if "groups" not in k}, follow_redirects=False).status_code == 403
    monkeypatch.delenv("PM_PROXY_KEY")
    r = client.post("/project/alpha/log", data={"text": "no"}, headers=STRICT, follow_redirects=False)
    assert r.status_code == 403 and "no shared secret is configured" in r.text


def test_proxy_header_names_are_configurable(client, store, strict, monkeypatch):
    monkeypatch.setenv("PM_PROXY_KEY_HEADER", "X-Edge-Key")
    monkeypatch.setenv("PM_PROXY_USER_HEADER", "X-Edge-User")
    r = client.post("/project/alpha/log", data={"text": "ok"}, headers={"X-Edge-Key": "s3cret-placeholder", "X-Edge-User": "erin"}, follow_redirects=False)
    assert r.status_code == 303 and last_event(store, "project.log")["actor"] == "erin"
    assert client.post("/project/alpha/log", data={"text": "no"}, headers=STRICT, follow_redirects=False).status_code == 403


def test_username_mode_needs_a_user_name_but_no_secret(client, store, monkeypatch):
    monkeypatch.setenv("PM_PROXY_IDENTITY", "username")
    assert client.post("/project/alpha/log", data={"text": "no"}, follow_redirects=False).status_code == 403
    assert client.post("/project/alpha/log", data={"text": "yes"}, headers={"X-authentik-username": "frank"}, follow_redirects=False).status_code == 303


def test_an_unknown_mode_fails_closed_and_off_does_nothing(client, store, monkeypatch):
    monkeypatch.setenv("PM_PROXY_IDENTITY", "strcit")
    r = client.post("/project/alpha/log", data={"text": "no"}, follow_redirects=False)
    assert r.status_code == 403 and "not valid" in r.text
    monkeypatch.setenv("PM_PROXY_IDENTITY", "off")
    assert client.post("/project/alpha/log", data={"text": "yes"}, follow_redirects=False).status_code == 303
    monkeypatch.setenv("PM_PROXY_IDENTITY", "")
    assert client.post("/project/alpha/log", data={"text": "yes"}, follow_redirects=False).status_code == 303


def test_the_api_is_not_gated_by_proxy_identity_and_cannot_pass_a_human_gate(client, store, strict):
    assert client.post("/api/v1/projects", json={"slug": "viaapi", "title": "x"}).status_code == 200
    gate = store.gate_request("alpha", "Review", HUMAN)
    assert client.post(f"/api/v1/gates/{gate['id']}/approve").status_code == 403  # still an agent: refused by the human gate


def test_both_checks_apply_together(client, store, strict):
    r = client.post("/project/alpha/log", data={"text": "x"}, headers={**STRICT, **EVIL}, follow_redirects=False)
    assert r.status_code == 403  # a good key does not excuse a foreign origin
    r = client.post("/project/alpha/log", data={"text": "x"}, headers={**STRICT, "Origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303


# ---------- configuration and documentation ----------
def test_compose_file_cannot_turn_on_a_refusing_mode_and_env_example_uses_placeholders():
    compose = (ROOT / "docker-compose.yml").read_text()
    for m in re.findall(r"PM_PROXY_IDENTITY\S*", compose):
        assert re.search(r":-off\}", compose), "an optional variable must default to off"
    assert not re.search(r"PM_PROXY_IDENTITY:\s*[\"']?(username|strict)", compose)
    env = (ROOT / ".env.example").read_text()
    for name in ("PM_ALLOWED_ORIGINS", "PM_PROXY_IDENTITY", "PM_PROXY_KEY", "PM_PROXY_KEY_HEADER", "PM_PROXY_USER_HEADER",
                 "PM_PROXY_GROUPS_HEADER", "PM_REQUIRED_GROUP"):
        assert re.search(rf"^#?\s*{name}=", env, re.M), name
    assert re.search(r"^PM_PROXY_IDENTITY=off\s*$", env, re.M) or re.search(r"^#\s*PM_PROXY_IDENTITY=off", env, re.M)
    assert not re.search(r"^PM_PROXY_KEY=\S", env, re.M) or "placeholder" in env.lower() or "change-me" in env.lower()
    assert "example.com" in env  # placeholders use the reserved example domain


def test_docs_have_the_generic_h2_h3_h4_steps_and_the_verification_commands():
    doc = (ROOT / "docs" / "web-hardening.md").read_text()
    for needle in ("## H1", "## H2", "## H3", "## H4", "header_up", "302", "Permission denied", "curl", "PM_PROXY_IDENTITY",
                   "PM_ALLOWED_ORIGINS", "X-Forwarded-Host"):
        assert needle in doc, needle
    assert not re.search(r"\.ts\.net|192\.168", doc, re.I)
