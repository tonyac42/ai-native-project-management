"""TICKET-0050: the project screens (S0 header counts, S1 Bridge, S2 list and Cleanup, S3 New, S4 page and Edit,
S7 Unsorted, S8 Merge, S9 Trash) as TestClient tests: a request, then assertions on status and text.

Checks that need the importer of TICKET-0049 (re-running an import and seeing Tombstoned, a kept local field, an alias
applied) are marked PENDING-0049 in comments; here they are covered up to the rules file the importer will read."""

import hashlib
import json
import re
import shlex
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import HUMAN
from pm import api, cli, interchange, lifecycle, rules, ui_projects
from pm.adapters import ticket_folder
from pm.app import app
from pm.store import Store


@pytest.fixture()
def client(store):
    return TestClient(app)


@pytest.fixture()
def mirrored(store, tickets):
    header, recs = ticket_folder.read(tickets)
    interchange.apply(store, interchange.plan(store, recs, header), HUMAN, "t1")
    return store


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in Path(root).rglob("*") if p.is_file()):
        h.update(str(f.relative_to(root)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()


def annunciator(html: str) -> str:
    return re.search(r'<ul class="annunciator".*?</ul>', html, re.S).group(0)


def count(html: str, label: str) -> int:
    return int(re.search(label + r" <b>(\d+)</b>", annunciator(html)).group(1))


def post(client, path, **data):
    return client.post(path, data=data, follow_redirects=False)


def actions(store, n=100):
    return [e["action"] for e in reversed(store.events(n))]


# ---------- S0: shell ----------
def test_s0_projects_count_equals_bridge_rows_and_hide_moves_the_counts(client, store):
    for s in ("alpha", "beta", "gamma"):
        store.project_new(s, s.title(), HUMAN)
    html = client.get("/").text
    rows = re.findall(r'<td><a href="/project/([^"]+)">', html)
    assert count(html, "Projects") == len(rows) == 3 and "hidden)" not in annunciator(html)
    r = post(client, "/project/beta/hide")
    assert r.status_code == 303
    html = client.get("/").text
    assert count(html, "Projects") == 2 and "(1 hidden)" in annunciator(html)
    assert len(re.findall(r'<td><a href="/project/([^"]+)">', html)) == 2
    post(client, "/project/gamma/archive")
    assert count(client.get("/").text, "Projects") == 1 and "(2 hidden)" in annunciator(client.get("/").text)


def test_s0_every_page_including_404_and_500_has_toggle_nav_and_footer(client, store, monkeypatch):
    store.project_new("alpha", "Alpha", HUMAN)
    paths = ["/", "/projects", "/projects/new", "/projects/cleanup", "/trash", "/project/alpha", "/project/alpha/edit",
             "/project/alpha/merge", "/project/alpha/archive", "/project/alpha/trash", "/project/unsorted", "/nope", "/project/ghost"]
    for path in paths:
        html = client.get(path).text
        assert 'class="rocker"' in html and 'aria-label="Primary"' in html and "Modules loaded" in html, path
        assert "built-in method" not in html, path
    monkeypatch.setattr(lifecycle, "project_rows", lambda *a, **k: 1 / 0)
    boom = TestClient(app, raise_server_exceptions=False).get("/")
    assert boom.status_code == 500 and 'class="rocker"' in boom.text and "division" not in boom.text


def test_s0_autonomy_shows_the_project_in_view(client, store):
    store.project_new("alpha", "Alpha", HUMAN, autonomy="gated")
    assert "Autonomy <b>gated</b>" in annunciator(client.get("/project/alpha").text)
    assert "Autonomy <b>per project</b>" in annunciator(client.get("/").text)


# ---------- S1: Bridge ----------
def test_s1_empty_store_shows_two_buttons_and_no_table(client):
    html = client.get("/").text
    assert "No projects yet." in html and 'href="/projects/new"' in html and 'href="/interchange"' in html
    assert "<table" not in html and "pm project new" in html


def test_s1_hidden_project_absent_from_table_and_present_under_the_hidden_filter(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    store.project_new("shy", "Shy project", HUMAN)
    lifecycle.hide(store, "shy", HUMAN)
    assert "Shy project" not in client.get("/").text
    assert "Shy project" in client.get("/?show=hidden").text
    assert "No projects match this filter." in client.get("/?show=archived").text
    assert "Shy project" in client.get("/?show=all").text


def test_s1_pending_gate_in_archived_project_is_not_awaiting_but_is_in_the_quiet_line(client, store):
    store.project_new("alpha", "Alpha", HUMAN, "software", "autopilot")
    store.project_new("beta", "Beta", HUMAN)
    store.stage_next("alpha", HUMAN)
    assert "Approve" in client.get("/").text
    post(client, "/project/alpha/archive", confirm="1")
    html = client.get("/").text
    awaiting = html.split("Awaiting you", 1)[1].split("Projects</h2>", 1)[0]
    assert "G-0001" not in awaiting and "No gate is waiting for a decision." in awaiting
    assert "1 waiting item is in hidden or archived projects" in html and 'href="/projects?show=waiting"' in html
    assert count(html, "Gates pending") == 0
    assert "Alpha" in client.get("/projects?show=waiting").text and "Beta" not in client.get("/projects?show=waiting").text
    assert client.get("/api/v1/gates?status=pending").json()["data"][0]["id"] == "G-0001"  # never lost
    assert "G-0001" in client.get("/project/alpha").text


def test_s1_bridge_filters_groups_and_finished_details(client, store):
    store.project_new("a1", "Ant", HUMAN, group="insects")
    store.project_new("b1", "Bee", HUMAN, group="insects")
    store.project_new("c1", "Cat", HUMAN, group="mammals")
    store.project_new("d1", "Done thing", HUMAN)
    store.project_set("d1", {"status": "done"}, HUMAN)
    store.project_new("p1", "Paused thing", HUMAN)
    store.project_set("p1", {"status": "paused"}, HUMAN)
    html = client.get("/").text
    assert '<th colspan="' in html and ">insects</th>" in html and ">mammals</th>" in html
    assert "Finished (1)" in html and "Paused thing" in html
    assert re.search(r"<td><a href=\"/project/p1\">Paused thing", client.get("/?show=paused").text)
    assert "Ant" not in client.get("/?show=paused").text


def test_s1_ready_column_counts_app_ready_and_brain_ready_is_only_a_badge(client, mirrored):
    st = mirrored
    rec = st.get("brain:item/0042")
    rec["x-brain"] = {**rec.get("x-brain", {}), "ready": True}  # what the importer of 0049 will record
    st.save(rec, HUMAN, "item.update")
    row = re.search(r'<tr class="plate[^"]*">\s*<td><a href="/project/kitchen-timer">.*?</tr>', client.get("/").text, re.S).group(0)
    cells = re.findall(r'<td class="num">([^<]*)</td>', row)
    assert cells[-2] == "" and cells[-1] == ""  # Ready and Gates are blank: the brain's flag does not count
    assert "ready in the brain" in client.get("/project/kitchen-timer").text
    st.project_new("mine", "Mine", HUMAN)
    ref = st.item_new("mine", "x", HUMAN)["ref"]
    post(client, "/item/set", ref=ref, field="ready", value="true")
    row = re.search(r'<tr class="plate[^"]*">\s*<td><a href="/project/mine">.*?</tr>', client.get("/").text, re.S).group(0)
    assert re.findall(r'<td class="num">([^<]*)</td>', row)[-2] == "1"


# ---------- S2a: project list ----------
def test_s2a_list_search_sort_filters_and_row_actions(client, store):
    store.project_new("zebra", "Zebra", HUMAN, group="b")
    store.project_new("apple", "Apple", HUMAN, group="a")
    store.item_new("zebra", "one", HUMAN)
    html = client.get("/projects").text
    assert html.index("Apple") < html.index("Zebra")
    assert client.get("/projects?sort=open").text.index("Zebra") < client.get("/projects?sort=open").text.index("Apple")
    assert client.get("/projects?sort=group").text.index("Apple") < client.get("/projects?sort=group").text.index("Zebra")
    assert "Zebra" in client.get("/projects?q=ZEB").text and "Apple" not in client.get("/projects?q=ZEB").text
    for label in ("Open", "Edit", "Hide", "Archive", "Export", "Trash"):
        assert f">{label}</" in html, label
    assert 'href="/projects/new"' in html and 'href="/projects/cleanup"' in html
    lifecycle.hide(store, "apple", HUMAN)
    assert "Apple" not in client.get("/projects").text
    hidden = client.get("/projects?show=hidden").text
    assert "Apple" in hidden and "Hidden</span>" in hidden and ">Unhide</button>" in hidden
    lifecycle.archive(store, "zebra", HUMAN)
    assert ">Restore</button>" in client.get("/projects?show=archived").text
    assert "No projects match this filter." in client.get("/projects?q=nothing-like-this").text
    assert client.get("/projects?show=bogus").status_code == 200  # an unknown filter falls back to the default


def test_s2a_empty_state_names_the_next_step_and_the_cli_twin(client):
    html = client.get("/projects").text
    assert "No projects yet." in html and "New project" in html and "Import" in html and "pm project new" in html


def test_s2a_row_hide_posts_and_returns_to_the_list_with_a_notice_and_undo(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    r = post(client, "/project/alpha/hide", next="/projects?show=active")
    assert r.status_code == 303 and r.headers["location"].startswith("/projects?show=active&done=project-hidden&ref=alpha")
    page = client.get(r.headers["location"]).text
    assert "Project hidden." in page and 'action="/project/alpha/unhide"' in page and ">Undo</button>" in page
    undo = post(client, "/project/alpha/unhide")
    assert store.project("alpha")["hidden"] is False and "project-unhidden" in undo.headers["location"]


# ---------- notices and redirects (screens section 0) ----------
def test_notices_use_fixed_copy_never_the_query_string(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    page = client.get("/project/alpha?done=<script>alert(1)</script>&ref=<img src=x>").text
    assert "<script>alert" not in page and "notice" not in page.split("<main", 1)[0]
    page = client.get("/project/alpha?done=project-hidden&ref=<script>x</script>").text
    assert "Project hidden." in page and "<script>x" not in page and ">Undo</button>" not in page  # a bad ref drops the Undo
    page = client.get("/project/alpha?done=project-hidden&ref=alpha&extra=SECRET-VALUE").text
    assert "SECRET-VALUE" not in page
    assert client.get("/project/alpha?done=nothing-known&ref=alpha").text.count('role="status"') == 0


@pytest.mark.parametrize("target", ["//evil.example/x", "https://evil.example", "/\\evil", "evil", "/ok\r\nX: y"])
def test_redirect_targets_are_validated_local_paths(client, store, target):
    store.project_new("alpha", "Alpha", HUMAN)
    r = post(client, "/project/alpha/hide", next=target)
    assert r.status_code == 303 and r.headers["location"].startswith("/project/alpha?done=")


# ---------- S2b, S2c: cleanup ----------
def test_s2b_cleanup_columns_flags_and_empty_state(client, mirrored):
    st = mirrored
    html = client.get("/projects/cleanup").text
    assert "Nothing came from an import" not in html
    row = re.search(r'<tr class="plate[^"]*">\s*<td><input type="checkbox".*?</tr>', html, re.S).group(0)
    assert "kitchen-timer" in row and "import" in row and "(brain)" in row and ">2<" in row and "Pending gate" not in row
    assert "Select all single-ticket projects" not in html
    st.project_new("solo", "Solo", HUMAN)
    st.item_new("solo", "only one", HUMAN)
    html = client.get("/projects/cleanup").text
    assert "Single ticket" in html and "Select all single-ticket projects" in html
    assert 'value="solo" id="pick-solo"' in html and "checked" not in re.search(r'value="solo" id="pick-solo"[^>]*>', html).group(0)
    assert re.search(r'value="solo" id="pick-solo"[^>]*checked', client.get("/projects/cleanup?select=Single%20ticket").text)
    only = client.get("/projects/cleanup?flag=Single%20ticket").text
    body = only.split("<tbody>")[1].split("</tbody>")[0]
    assert "Solo" in body and "kitchen-timer" not in body
    for b in ("Hide", "Archive", "Trash", "Merge into..."):
        assert f">{b}</button>" in html


def test_s2b_cleanup_with_only_manual_projects_says_there_is_nothing_to_clean(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    assert "Nothing came from an import, so there is nothing to clean up." in client.get("/projects/cleanup").text


def test_s2c_two_projects_hide_confirmation_then_two_events(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    store.project_new("beta", "Beta", HUMAN)
    page = client.get("/projects/cleanup/confirm?action=hide&slugs=alpha&slugs=beta").text
    assert "Hide: 2 projects" in page and "Alpha" in page and "Beta" in page and "source system are not changed" in page
    assert store.project("alpha")["hidden"] is False  # a GET changes nothing
    r = client.post("/projects/cleanup/apply", data={"action": "hide", "slugs": ["alpha", "beta"]})
    assert r.status_code == 200 and "Hide: 2 done, 0 skipped" in r.text
    assert store.project("alpha")["hidden"] and store.project("beta")["hidden"]
    assert actions(store).count("project.hide") == 2
    assert "Alpha" in client.get("/projects/cleanup/confirm?action=hide&slugs=alpha,beta").text  # comma form works too


def test_s2c_bulk_reports_done_and_skipped_with_reasons(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    store.project_new("beta", "Beta", HUMAN)
    lifecycle.hide(store, "beta", HUMAN)
    r = client.post("/projects/cleanup/apply", data={"action": "hide", "slugs": ["alpha", "beta", "ghost"]})
    assert "1 done, 2 skipped" in r.text and "already hidden" in r.text and "ghost" in r.text
    assert client.get("/projects/cleanup/confirm?action=hide").status_code == 422  # nothing selected
    assert client.get("/projects/cleanup/confirm?action=purge&slugs=alpha").status_code == 400
    assert client.get("/projects/cleanup/confirm?action=merge&slugs=alpha").status_code == 422  # no target chosen


def test_s2c_trash_with_pm_owned_items_needs_the_typed_slug_checked_on_the_server(client, store, tmp_path):
    store.project_new("alpha", "Alpha", HUMAN)
    store.item_new("alpha", "mine", HUMAN)
    store.project_new("empty", "Empty", HUMAN)
    page = client.get("/projects/cleanup/confirm?action=trash&slugs=alpha&slugs=empty").text
    assert 'name="confirm__alpha"' in page and 'name="confirm__empty"' not in page and "No typing needed." in page
    r = client.post("/projects/cleanup/apply", data={"action": "trash", "slugs": ["alpha", "empty"], "confirm__alpha": "wrong"})
    assert r.status_code == 422 and "Type alpha to confirm." in r.text
    assert store.get("pm:project/alpha") and store.get("pm:project/empty")  # nothing ran
    r = client.post("/projects/cleanup/apply", data={"action": "trash", "slugs": ["alpha", "empty"], "confirm__alpha": "alpha"})
    assert r.status_code == 200 and "2 done, 0 skipped" in r.text
    assert "Alpha" not in client.get("/projects?show=all").text
    trash = client.get("/trash").text
    assert "Alpha" in trash and "Restore" in trash
    assert {t["slug"] for t in rules.tombstones(store)} == {"alpha", "empty"}  # PENDING-0049: the re-run import lists them as Tombstoned


def test_s2_source_folder_hash_is_unchanged_by_every_screen_action(client, mirrored, tickets):
    before = tree_hash(tickets)
    st = mirrored
    st.project_new("other", "Other", HUMAN)
    for path, data in [("/project/kitchen-timer/hide", {}), ("/project/kitchen-timer/unhide", {}),
                       ("/project/kitchen-timer/archive", {"confirm": "1"}), ("/project/kitchen-timer/restore", {}),
                       ("/project/kitchen-timer/edit", {"title": "Timer", "status": "active"}),
                       ("/project/kitchen-timer/trash", {}), ("/trash/kitchen-timer/restore", {}),
                       ("/project/kitchen-timer/merge", {"into": "other"})]:
        assert client.post(path, data=data, follow_redirects=False).status_code == 303, path
    mid = lifecycle.trash_entries(st)[0]["merge_id"]
    assert client.post(f"/trash/merges/{mid}/undo", follow_redirects=False).status_code == 303
    assert tree_hash(tickets) == before


# ---------- S3: new project ----------
NEW_FIELDS = ("Title", "Slug", "Module", "Project type", "Method", "Autonomy", "Group", "Starting description", "standard spec outline")


def test_s3_form_shows_all_fields_and_the_cli_twin(client, store):
    html = client.get("/projects/new").text
    for f in ("Title", "Slug", "Module", "Project type", "Autonomy", "Group", "Starting description", "Use the standard spec outline"):
        assert f in html, f
    for key in ("advise", "propose", "gated"):
        assert f'id="autonomy-{key}"' in html
    assert 'id="autonomy-propose"' in html and re.search(r'id="autonomy-propose"[^>]*checked', html)
    assert "None (core)" in html and "Generic project" in html and "Define" in html  # phases of the generic type
    assert 'list="groups"' in html and "pm project new &lt;slug&gt;" in html and 'name="outline"' in html and "checked" in html.split('id="outline"')[1][:40]
    assert 'aria-describedby="hint-slug"' in html
    learn = client.get("/projects/new?module=learning").text
    assert "Skill acquisition" in learn and "Scope the skill" in learn and "Narrow, wide, narrow" in learn
    store.project_new("grp", "G", HUMAN, group="existing-group")
    assert '<option value="existing-group">' in client.get("/projects/new").text
    assert 'formmethod="get"' in learn and "<noscript>" in learn  # the reload also works without scripts


def test_s3_title_only_creates_a_project_with_defaults(client, store):
    r = post(client, "/projects/new", title="Learn sheet music")
    assert r.status_code == 303 and r.headers["location"] == "/project/learn-sheet-music?done=project-created&ref=learn-sheet-music"
    p = store.project("learn-sheet-music")
    assert (p["module"], p["project_type"], p["autonomy"], p["stage"], p["slug"]) == (None, "generic", "propose", "define", "learn-sheet-music")
    assert p["origin"] == {"kind": "manual"} and p["hidden"] is False and p["body"] == ""
    ev = store.events(1)[0]
    assert (ev["action"], ev["class"], ev["via"]) == ("project.create", "human", "web")
    page = client.get(r.headers["location"]).text
    assert "Project created." in page and "Define" in page


def test_s3_module_and_type_are_stored_and_the_page_shows_that_modules_phases(client, store):
    r = post(client, "/projects/new", title="Learn sheet music", slug="sheet-music", module="learning", project_type="skill",
             method="narrow-wide-narrow", autonomy="gated", group="music", description="Read music by Christmas.", outline="on")
    assert r.status_code == 303
    p = store.project("sheet-music")
    assert (p["module"], p["project_type"], p["stage"], p["method"], p["autonomy"], p["group"]) == \
        ("learning", "skill", "scope", "narrow-wide-narrow", "gated", "music")
    assert p["body"].startswith("Read music by Christmas.") and "## 1. Purpose and mission" in p["body"] and "## 10." in p["body"]
    page = client.get("/project/sheet-music").text
    assert "Scope the skill" in page and "Learning module" in page and "Autonomy gated" in page and "Group music" in page
    assert "Read music by Christmas." in page and "Purpose and mission" in page
    plain = post(client, "/projects/new", title="No outline", slug="no-outline")
    assert store.project("no-outline")["body"] == ""


def test_s3_duplicate_reserved_and_trashed_slugs_show_field_errors_not_a_stack_trace(client, store):
    store.project_new("taken", "Taken", HUMAN)
    r = post(client, "/projects/new", title="Another", slug="taken")
    assert r.status_code == 409 and "Project taken already exists." in r.text and 'value="Another"' in r.text
    assert 'aria-describedby="err-slug hint-slug"' in r.text and "Traceback" not in r.text
    for word in ("new", "trash", "cleanup", "unsorted"):
        r = post(client, "/projects/new", title="X", slug=word)
        assert r.status_code == 422 and "reserved" in r.text, word
    r = post(client, "/projects/new", title="  ")
    assert r.status_code == 422 and "A title is required." in r.text
    r = post(client, "/projects/new", title="T" * 101)
    assert r.status_code == 422 and "1 to 100 characters" in r.text
    r = post(client, "/projects/new", title="X", slug="a")
    assert r.status_code == 422 and "2 to 40 characters" in r.text
    r = post(client, "/projects/new", title="X", slug="ok-one", module="learning", project_type="nope")
    assert r.status_code == 422 and "has no project type nope" in r.text and 'value="learning" selected' in r.text
    store.project_new("gone", "Gone", HUMAN)
    lifecycle.trash_project(store, "gone", HUMAN)
    r = post(client, "/projects/new", title="Gone", slug="gone")
    assert r.status_code == 409 and "A trashed project already uses this name. Restore it, or choose another." in r.text and 'href="/trash"' in r.text


def test_s3_created_record_validates_exports_and_reimports_unchanged_and_the_cli_twin_matches(client, store, tmp_path, capsys, monkeypatch):
    post(client, "/projects/new", title="Twin", slug="twin", module="learning", project_type="skill", group="g", autonomy="gated")
    path = store.ws / "projects" / "twin" / "project.md"
    assert cli.main(["schema", "validate", str(path), "--json"]) == 0
    capsys.readouterr()
    header, recs = interchange.export_project(store, "twin")
    pl = interchange.plan(store, recs, header)
    assert pl["counts"]["create"] == 0 and pl["counts"]["update"] == 0 and not pl["errors"]
    other = Store(tmp_path / "second")
    other.init(confirm=True)
    monkeypatch.setenv("PM_DATA_DIR", str(other.root))
    rc = cli.main(["project", "new", "twin", "--title", "Twin", "--module", "learning", "--type", "skill", "--group", "g",
                   "--autonomy", "gated", "--as-human", "--yes", "--actor", "human", "--json"])
    capsys.readouterr()
    assert rc == 0
    strip = lambda r: {k: v for k, v in r.items() if k not in ("created", "updated")}  # noqa: E731
    assert strip(Store(other.root).project("twin")) == strip(store.project("twin"))
    assert Store(other.root).events(1)[0]["action"] == store.events(1)[0]["action"] == "project.create"


# ---------- S4a: project page ----------
def test_s4a_page_shows_the_whole_body_actions_and_empty_states(client, store):
    body = "Purpose line.\n\n## Decisions\n" + "\n".join(f"Decision number {n}." for n in range(60)) + "\n\n## Open questions\nWho decides?\n"
    store.project_new("alpha", "Alpha", HUMAN, body=body)
    page = client.get("/project/alpha").text
    assert "Decision number 59." in page and "Who decides?" in page and "Purpose line." in page and "<h3>Decisions</h3>" in page
    for a in ("Edit", "Hide", "Archive", "Export", "Merge into...", "Trash"):
        assert re.search(rf">{re.escape(a)}</(a|button)>", page), a
    assert "This project has no items. Add one below" in page and "This project has no gates yet." in page
    assert "Nothing has been logged on this project yet." in page and "pm project hide alpha" in page
    store.project_new("bare", "Bare", HUMAN)
    assert "No spec is written." in client.get("/project/bare").text
    lifecycle.ensure_unsorted(store, HUMAN)
    sys_page = client.get("/project/unsorted").text
    assert "Everything has a project." in sys_page  # the system project has its own page and offers no archive or trash


def test_s4a_system_project_offers_only_hide_and_unhide(client, store):
    lifecycle.ensure_unsorted(store, HUMAN)
    html = client.get("/project/unsorted").text
    assert ">Hide</button>" in html
    for offered in (">Archive<", ">Trash<", ">Merge into...<", ">Edit<"):
        assert offered not in html, offered
    post(client, "/project/unsorted/hide")
    assert ">Unhide</button>" in client.get("/project/unsorted").text
    assert post(client, "/project/unsorted/archive", confirm="1").status_code == 422
    assert post(client, "/project/unsorted/trash").status_code == 422


def test_s4a_add_item_with_estimate_and_body_log_note_and_item_filters(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    r = post(client, "/project/alpha/item", title="Write it", kind="task", priority="P1", estimate_value="2.5", estimate_unit="hours", body="Details.")
    assert r.status_code == 303 and "item-added" in r.headers["location"]
    item = store.query("item")[0]
    assert item["estimate"] == {"unit": "hours", "value": 2.5} and item["body"] == "Details." and item["ready"] is False and item["priority"] == "P1"
    assert post(client, "/project/alpha/item", title="Bad", estimate_value="lots").status_code == 422
    assert post(client, "/project/alpha/item", title=" ").status_code == 422
    r = post(client, "/project/alpha/log", text="Kicked off")
    assert "note-added" in r.headers["location"]
    page = client.get("/project/alpha").text
    assert "Kicked off" in page and "human: Kicked off" in page
    store.item_new("alpha", "Blocked one", HUMAN, blocked=True)
    assert "Blocked one" in client.get("/project/alpha?items=blocked").text and "Write it" not in client.get("/project/alpha?items=blocked").text
    assert "Write it" in client.get("/project/alpha?items=open").text and "No items" not in client.get("/project/alpha?items=ready").text


def test_s4a_problem_and_solution_panes_only_when_items_carry_space(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    store.item_new("alpha", "plain", HUMAN)
    assert "Problem and solution" not in client.get("/project/alpha").text
    store.item_new("alpha", "the issue", HUMAN, space="problem")
    html = client.get("/project/alpha").text
    assert "Problem and solution" in html and "the issue" in html


def test_s4a_mirrored_items_have_disabled_controls_a_badge_and_forged_posts_get_403(client, mirrored):
    html = client.get("/project/kitchen-timer").text
    assert 'class="badge quiet">Brain<' in html and "Items from the brain are changed with bin/tickets." in html
    assert html.count("disabled title=\"This ticket belongs to the brain\"") >= 4
    for field, value in (("ready", "true"), ("status", "review"), ("priority", "P1")):  # priority is source-owned (lifecycle 5)
        r = post(client, "/item/set", ref="brain:item/0042", field=field, value=value)
        assert r.status_code == 403 and "This ticket belongs to the brain." in r.text, field
    assert mirrored.get("brain:item/0042")["status"] == "backlog" and mirrored.get("brain:item/0042")["ready"] is False
    assert mirrored.get("brain:item/0042")["priority"] == "P2"
    assert mirrored.item_set("brain:item/0042", {"due": "2027-01-01"}, HUMAN)["due"] == "2027-01-01"  # a local field stays editable
    mirrored.project_new("mine", "Mine", HUMAN)
    own = mirrored.item_new("mine", "own", HUMAN)["ref"]
    assert post(client, "/item/set", ref=own, field="ready", value="true").status_code == 303


# ---------- S4b: edit ----------
def test_s4b_edit_form_fields_slug_is_read_only(client, store):
    store.project_new("alpha", "Alpha", HUMAN, body="Spec text.")
    html = client.get("/project/alpha/edit").text
    for f in ("Title", "Group", "Status", "Module", "Project type", "Autonomy", "Spec"):
        assert f in html, f
    assert "A slug does not change. To use another name, merge this project into a new one." in html
    assert 'name="slug"' not in html and "Spec text." in html and "pm project set" in html


def test_s4b_edit_title_records_local_fields_and_event(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    r = post(client, "/project/alpha/edit", title="Alpha renamed", status="active", module="", project_type="generic", method="",
             autonomy="propose", group="", body="")
    assert r.status_code == 303 and "project-updated" in r.headers["location"]
    p = store.project("alpha")
    assert p["title"] == "Alpha renamed" and p["x-pm"]["local_fields"] == ["title"]  # PENDING-0049: a re-import must keep it
    ev = store.events(1)[0]
    assert ev["action"] == "project.update" and ev["detail"] == ["title"]
    r = post(client, "/project/alpha/edit", title="", status="active", module="", project_type="generic", autonomy="propose")
    assert r.status_code == 422 and "1 to 100 characters" in r.text and 'aria-describedby="err-title"' in r.text
    r = post(client, "/project/alpha/edit", title="Alpha renamed", status="active", module="", project_type="generic", autonomy="propose", group="x" * 70)
    assert r.status_code == 422 and "60 characters" in r.text


def test_s4b_type_change_shows_a_preview_naming_the_new_stage_and_confirming_keeps_pending_gates(client, store):
    store.project_new("alpha", "Alpha", HUMAN, "software", "autopilot")
    g = store.stage_next("alpha", HUMAN)["gate"]
    fields = dict(title="Alpha", status="active", module="learning", project_type="skill", method="", autonomy="propose", group="", body="")
    r = post(client, "/project/alpha/edit", **fields)
    assert r.status_code == 200 and "Preview: change type of Alpha" in r.text
    assert "<b>scope</b>" in r.text and "Scope the skill" in r.text and g["id"] in r.text and "stay pending" in r.text
    assert store.project("alpha")["module"] == "software"  # the preview wrote nothing
    r = post(client, "/project/alpha/edit", confirm="1", **fields)
    assert r.status_code == 303
    p = store.project("alpha")
    assert (p["module"], p["stage"]) == ("learning", "scope") and store.gates("alpha", "pending")[0]["id"] == g["id"]
    page = client.get("/project/alpha/edit?module=software").text
    assert "Feature loop" in page and "Code review" in page  # the type list and phases follow the chosen module


# ---------- archive and trash from the project page ----------
def test_s4_archive_with_pending_gate_asks_first_lists_it_and_leaves_it_pending(client, store):
    store.project_new("alpha", "Alpha", HUMAN, "software", "autopilot")
    g = store.stage_next("alpha", HUMAN)["gate"]
    r = post(client, "/project/alpha/archive")
    assert r.status_code == 303 and r.headers["location"] == "/project/alpha/archive" and store.project("alpha")["status"] == "active"
    page = client.get("/project/alpha/archive").text
    assert g["id"] in page and "Archive anyway" in page and "Archiving rejects nothing" in page
    r = post(client, "/project/alpha/archive", confirm="1")
    assert "project-archived" in r.headers["location"] and store.project("alpha")["status"] == "archived"
    assert store.gates("alpha", "pending")[0]["id"] == g["id"]
    store.project_new("beta", "Beta", HUMAN)
    assert "project-archived" in post(client, "/project/beta/archive").headers["location"]  # no gates: no confirmation
    page = client.get("/project/alpha").text
    assert ">Restore</button>" in page and "Status archived" in page
    assert "project-restored" in post(client, "/project/alpha/restore").headers["location"]


def test_s4_trash_then_undo_from_the_notice_restores_the_project_with_the_same_items(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    ref = store.item_new("alpha", "Keep me", HUMAN)["ref"]
    page = client.get("/project/alpha/trash").text
    assert 'name="confirm"' in page and "1 item" in page and "source system are not changed" in page
    r = post(client, "/project/alpha/trash", confirm="nope")
    assert r.status_code == 422 and "Type the slug alpha to confirm" in r.text and store.get("pm:project/alpha")
    r = post(client, "/project/alpha/trash", confirm="alpha")
    assert r.status_code == 303 and r.headers["location"].startswith("/projects?done=project-trashed&ref=alpha")
    assert store.get(ref) is None and "Alpha" not in client.get("/projects?show=all").text
    notice = client.get(r.headers["location"]).text
    assert "moved to the trash" in notice and 'action="/trash/alpha/restore"' in notice
    undo = post(client, "/trash/alpha/restore")
    assert undo.status_code == 303 and undo.headers["location"].startswith("/project/alpha?done=project-untrashed")
    assert store.get(ref)["title"] == "Keep me" and rules.load(store)["tombstones"] == []
    assert "Alpha" in client.get("/").text


def test_s4_trash_page_of_a_project_without_pm_items_needs_no_typing(client, mirrored):
    page = client.get("/project/kitchen-timer/trash").text
    assert 'name="confirm"' not in page
    assert post(client, "/project/kitchen-timer/trash").status_code == 303


# ---------- S7: unsorted ----------
def test_s7_absent_unsorted_project_is_a_proper_empty_state_and_the_nav_hides_it(client, store):
    r = client.get("/project/unsorted")
    assert r.status_code == 200 and "Everything has a project." in r.text and "<table" not in r.text
    assert 'href="/project/unsorted"' not in client.get("/").text.split("<main", 1)[0]
    assert store.get("pm:project/unsorted") is None  # viewing it does not create it


def test_s7_unsorted_lists_tickets_with_raw_name_picker_and_remember(client, mirrored):
    st = mirrored
    st.project_new("home", "Home", HUMAN)
    raw = st.get("brain:item/0043")
    raw["x-brain"] = {**raw.get("x-brain", {}), "project_raw": "homeserver / backups"}
    st.save(raw, HUMAN, "item.update")
    st.item_set("brain:item/0043", {"project": "unsorted"}, HUMAN)
    st.item_set("brain:item/0042", {"project": "unsorted"}, HUMAN)
    home = client.get("/")
    assert "2 tickets have no project." in home.text and 'href="/project/unsorted"' in home.text.split("<main", 1)[0]
    page = client.get("/project/unsorted").text
    assert "homeserver / backups" in page and "Remember this" in page and "Move selected to" in page and "Pick a theme API" in page
    r = post(client, "/project/unsorted/move", ref="brain:item/0043", to="home", remember="on")
    assert r.status_code == 303
    moved = st.get("brain:item/0043")
    assert moved["project"] == "home" and moved["x-pm"]["project_pinned"] is True  # PENDING-0049: the next dry run honours the alias
    assert rules.load(st)["sources"]["brain"]["aliases"] == {"homeserver / backups": "home"}
    assert "1 ticket has no project." in client.get("/").text
    r = client.post("/project/unsorted/move", data={"refs": ["brain:item/0042"], "to": "home"}, follow_redirects=False)
    assert r.status_code == 303 and "item-moved" in r.headers["location"]
    assert rules.load(st)["sources"]["brain"]["aliases"] == {"homeserver / backups": "home"}  # no raw name, so no rule
    assert "Everything has a project." in client.get("/project/unsorted").text
    assert "No ticket" not in client.get("/").text and "have no project" not in client.get("/").text
    assert post(client, "/project/unsorted/move", to="home").status_code == 422


# ---------- S8: merge ----------
def test_s8_merge_preview_confirm_notice_and_undo(client, mirrored):
    st = mirrored
    st.project_new("other", "Other", HUMAN)
    page = client.get("/project/kitchen-timer/merge").text
    assert "Choose a project" in page and "Other (other)" in page and 'value="kitchen-timer"' not in page
    prev = client.get("/project/kitchen-timer/merge?into=other").text
    assert "item records move into Other" in prev and "Rule that will be written" in prev and "Source tickets are not changed." in prev
    assert "Confirm merge" in prev and "Cancel" in prev and st.get("brain:item/0042")["project"] == "kitchen-timer"
    assert "Confirm merge" not in client.get("/project/kitchen-timer/merge?into=ghost").text
    assert post(client, "/project/kitchen-timer/merge").status_code == 422
    r = post(client, "/project/kitchen-timer/merge", into="other")
    assert r.status_code == 303 and r.headers["location"].startswith("/project/other?done=project-merged&ref=mrg-")
    notice = client.get(r.headers["location"]).text
    assert "Projects merged." in notice and "/trash/merges/mrg-" in notice and ">Undo</button>" in notice
    assert st.get("brain:item/0042")["project"] == "other" and "Merged into other" in client.get("/trash").text
    mid = r.headers["location"].split("ref=")[1]
    undo = post(client, f"/trash/merges/{mid}/undo")
    assert undo.status_code == 303 and "merge-undone" in undo.headers["location"]
    assert st.get("brain:item/0042")["project"] == "kitchen-timer"  # PENDING-0049: a re-import after merge puts the tickets in the target


def test_s8_merge_undo_with_changed_record_is_refused_with_the_shared_error_page(client, mirrored):
    st = mirrored
    st.project_new("other", "Other", HUMAN)
    mid = lifecycle.merge(st, "kitchen-timer", "other", HUMAN)["merge_id"]
    st.item_set("brain:item/0042", {"due": "2027-01-01"}, HUMAN)  # a local-owned field: a source-owned one is refused
    r = post(client, f"/trash/merges/{mid}/undo")
    assert r.status_code == 409 and "changed since the merge" in r.text and 'class="rocker"' in r.text


def test_s8_system_projects_are_not_merge_targets_or_sources(client, store):
    lifecycle.ensure_unsorted(store, HUMAN)
    store.project_new("alpha", "Alpha", HUMAN)
    assert "Unsorted (holding project)" in client.get("/project/alpha/merge").text
    assert 'value="unsorted"' in client.get("/project/alpha/merge").text and "Other (unsorted)" not in client.get("/project/alpha/merge").text
    assert client.get("/project/unsorted/merge").status_code == 200  # the page loads; applying refuses a system source
    assert post(client, "/project/unsorted/merge", into="alpha").status_code == 422


# ---------- S9: trash ----------
def test_s9_empty_trash_state_and_no_purge_anywhere(client, store):
    html = client.get("/trash").text
    assert "The trash is empty. Removed projects wait here until you purge them from the command line." in html
    store.project_new("alpha", "Alpha", HUMAN)
    lifecycle.trash_project(store, "alpha", HUMAN)
    html = client.get("/trash").text
    assert "Alpha" in html and "Restore" in html and "pm trash purge" in html
    assert not re.search(r"<(button|a)[^>]*>\s*Purge", html, re.I) and "/purge" not in html
    assert client.post("/trash/alpha/purge").status_code in (404, 405) and client.post("/api/v1/trash/alpha/purge").status_code in (404, 405)


def test_s9_restore_returns_project_items_and_removes_the_tombstone(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    ref = store.item_new("alpha", "Item", HUMAN)["ref"]
    lifecycle.trash_project(store, "alpha", HUMAN, "alpha")
    assert rules.tombstones(store)[0]["slug"] == "alpha"
    entry_id = lifecycle.trash_entries(store)[0]["id"]
    r = post(client, f"/trash/{entry_id}/restore")
    assert r.status_code == 303
    assert store.get(ref) and rules.tombstones(store) == [] and "Alpha" in client.get("/").text
    assert "The trash is empty." in client.get("/trash").text


def test_s9_restore_conflict_is_shown_and_refused(client, store):
    store.project_new("alpha", "Alpha", HUMAN)
    lifecycle.trash_project(store, "alpha", HUMAN)
    store.save({"type": "project", "id": "alpha", "source": "pm", "title": "Squatter", "slug": "alpha", "status": "active", "project_type": "generic",
                "autonomy": "propose", "module": None}, HUMAN, "project.create")
    page = client.get("/trash").text
    assert "The slug alpha is now used by another project." in page and '<button class="act" disabled>Restore</button>' in page
    assert post(client, "/trash/alpha/restore").status_code == 409


# ---------- parity: every web action writes the same event as its CLI twin ----------
def test_ui_and_cli_twins_write_the_same_events(tmp_path, monkeypatch, capsys):
    def fresh(name):
        d = tmp_path / name
        monkeypatch.setenv("PM_DATA_DIR", str(d))
        api.reset_store()
        s = Store(d)
        s.init(confirm=True)
        return s

    def cli_run(*argv):
        rc = cli.main([*argv, "--as-human", "--yes", "--actor", "human", "--json"])
        out = capsys.readouterr().out
        assert rc == 0, out
        return json.loads(out)["data"]

    ui_store = fresh("ui")
    c = TestClient(app)
    P = lambda path, **d: c.post(path, data=d, follow_redirects=False)  # noqa: E731
    P("/projects/new", title="Alpha", slug="alpha")
    P("/projects/new", title="Beta", slug="beta")
    P("/project/alpha/item", title="One")
    P("/project/alpha/edit", title="Alpha two", status="active", module="", project_type="generic", method="", autonomy="propose", group="", body="")
    P("/project/alpha/log", text="note")
    P("/project/alpha/hide")
    P("/project/alpha/unhide")
    P("/project/alpha/archive", confirm="1")
    P("/project/alpha/restore")
    P("/project/alpha/merge", into="beta")
    mid = lifecycle.trash_entries(ui_store)[0]["merge_id"]
    P(f"/trash/merges/{mid}/undo")
    P("/project/alpha/stage")
    P("/gate/G-0001/approve")
    P("/project/alpha/trash", confirm="alpha")
    P("/trash/alpha/restore")
    P("/project/unsorted/move", ref="pm:item/0001", to="beta")
    P("/project/beta/archive", confirm="1")
    ui_events = actions(Store(ui_store.root))

    cli_store = fresh("cli")
    cli_run("project", "new", "alpha", "--title", "Alpha")
    cli_run("project", "new", "beta", "--title", "Beta")
    cli_run("item", "add", "--project", "alpha", "--title", "One")
    cli_run("project", "set", "alpha", "title=Alpha two")
    cli_run("project", "log", "alpha", "note")
    cli_run("project", "hide", "alpha")
    cli_run("project", "unhide", "alpha")
    cli_run("project", "archive", "alpha")
    cli_run("project", "restore", "alpha")
    mid = cli_run("project", "merge", "alpha", "beta")["merge_id"]
    cli_run("project", "merge", "--undo", mid)
    cli_run("project", "stage", "alpha")
    cli_run("gate", "approve", "G-0001")
    cli_run("project", "trash", "alpha", "--confirm", "alpha")
    cli_run("trash", "restore", "alpha")
    cli_run("item", "set", "pm:item/0001", "project=beta")
    cli_run("project", "archive", "beta")
    cli_events = actions(Store(cli_store.root))

    assert ui_events == cli_events, (ui_events, cli_events)
    assert {"project.create", "item.create", "project.update", "project.log", "project.hide", "project.unhide", "project.archive",
            "project.restore", "project.merge", "project.unmerge", "project.untrash", "project.trash", "gate.request", "gate.approve",
            "item.move"} <= set(ui_events)
    api.reset_store()


def test_every_cli_twin_line_on_the_pages_is_a_valid_command():
    parser = cli.build_parser()
    for name, line in ui_projects.TWINS.items():
        argv = [("x" if re.fullmatch(r"<[^>]+>", t) else re.sub(r"<[^>]+>", "x", t)) for t in shlex.split(line.replace("...", "dots"))]
        assert argv[0] == "pm", name
        try:
            parser.parse_args(argv[1:])
        except SystemExit:
            pytest.fail(f"twin {name!r} is not a valid command: {line}")


def test_new_screens_follow_the_style_rules_and_print_hides_actions(client, store):
    css = (Path(__file__).parents[1] / "src" / "pm" / "web" / "static" / "style.css").read_text()
    assert ".notice" in css.split("@media print", 1)[1] and "a.act" in css.split("@media print", 1)[1]
    store.project_new("alpha", "Alpha", HUMAN)
    for path in ("/", "/projects", "/projects/new", "/projects/cleanup", "/trash", "/project/alpha", "/project/alpha/edit", "/project/unsorted"):
        html = client.get(path).text
        assert "!" not in re.sub(r"<!doctype html>|<[^>]+>|<script.*?</script>", "", html, flags=re.S).replace("!=", ""), path
        assert not re.search("[\U0001F300-\U0001FAFF]", html) and "http://" not in html and "https://" not in html, path


# ---------- walk-through (screens S14), steps 2, 7, 8, 9 and 10, on a throwaway data directory ----------
def test_walkthrough_steps_2_7_8_9_10(client, mirrored, tickets):
    st = mirrored
    before = tree_hash(tickets)
    # step 2: a new project with the Learning module shows its phases
    r = post(client, "/projects/new", title="Learn sheet music", module="learning", project_type="skill")
    page = client.get(r.headers["location"]).text
    assert "Scope the skill" in page and "Practise" in page
    # step 7: hide one imported project: the header count falls and nothing waiting is reported
    st.project_new("other", "Other", HUMAN)
    n = count(client.get("/").text, "Projects")
    post(client, "/project/kitchen-timer/hide")
    home = client.get("/").text
    assert count(home, "Projects") == n - 1
    # the imported project holds a needs-input, human-required ticket, so the quiet line lists what waits
    assert "1 waiting item is in hidden or archived projects" in home
    post(client, "/project/kitchen-timer/unhide")
    # step 8: archive a project with a pending gate: the gate stays reachable from the quiet line
    st.project_new("gated", "Gated", HUMAN, "software", "autopilot")
    gate = st.stage_next("gated", HUMAN)["gate"]
    assert post(client, "/project/gated/archive").headers["location"] == "/project/gated/archive"
    post(client, "/project/gated/archive", confirm="1")
    home = client.get("/").text
    assert "1 waiting item is in hidden or archived projects" in home and 'href="/project/gated"' in home
    assert gate["id"] in client.get("/project/gated").text and st.gates("gated", "pending")
    # step 9: merge an imported project into another, then undo the merge from the Trash page
    r = post(client, "/project/kitchen-timer/merge", into="other")
    assert {i["project"] for i in st.query("item") if i["source"] == "brain"} == {"other"}
    trash = client.get("/trash").text
    assert "Undo merge" in trash
    mid = lifecycle.trash_entries(st)[0]["merge_id"]
    post(client, f"/trash/merges/{mid}/undo")
    assert {i["project"] for i in st.query("item") if i["source"] == "brain"} == {"kitchen-timer"}
    # step 10: trash a project; it leaves the lists and a rule is written; removing the tombstone is the way back
    post(client, "/project/kitchen-timer/trash")
    assert "Timer" not in client.get("/projects?show=all").text and [t["slug"] for t in rules.tombstones(st)] == ["kitchen-timer"]
    # PENDING-0049: the re-run import must list it as Tombstoned and create nothing; removing the tombstone lets it return as new
    assert rules.remove_tombstone(st, "kitchen-timer") is True and rules.tombstones(st) == []
    assert tree_hash(tickets) == before  # step 13: the source folder is byte-identical
