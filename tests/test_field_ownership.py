"""TICKET-0049: field ownership. A re-import changes only what its source owns (lifecycle section 5, draft review BUG-2, BUG-3)."""

import json

import pytest
from fastapi.testclient import TestClient

from conftest import HUMAN, import_folder, make_ticket, tree_hash
from pm import cli, importing, interchange, lifecycle
from pm.app import app
from pm.errors import PMError


@pytest.fixture()
def folder(tmp_path):
    root = tmp_path / "t"
    make_ticket(root, "backlog", "0001", "First", "alpha")
    make_ticket(root, "backlog", "0002", "Second", "beta")
    make_ticket(root, "review", "0003", "Third", "beta", est_tokens=5000)
    return root


@pytest.fixture()
def filled(store, folder):
    import_folder(store, folder, allow_new=True)
    return store


def reimport(store, folder, **kw):
    pl = importing.build_ticket_plan(store, folder, allow_new=True, **kw)
    interchange.apply(store, pl, HUMAN, "again")
    return pl


def test_project_records_from_an_adapter_are_create_once(filled, folder):
    """BUG-2: archive one project, rename another, re-import: nothing changes."""
    st = filled
    st.project_set("beta", {"title": "Beta renamed", "group": "team", "module": "learning", "project_type": "skill"}, HUMAN)
    lifecycle.archive(st, "alpha", HUMAN)
    before = {p["id"]: {k: v for k, v in p.items() if k not in ("x-brain", "external_ids")} for p in st.query("project")}
    pl = reimport(st, folder)
    ops = {o["ref"]: o for o in pl["operations"] if o["type"] == "project"}
    assert all(o["action"] == "skip" for o in ops.values())  # nothing differs except what the source owns
    after = {p["id"]: {k: v for k, v in p.items() if k not in ("x-brain", "external_ids")} for p in st.query("project")}
    assert after == before
    assert st.project("alpha")["status"] == "archived" and st.project("beta")["title"] == "Beta renamed"
    assert pl["kept_local"] >= 2  # status and title differ from what the adapter emits, and were kept


def test_a_project_import_changes_only_x_source_and_external_ids(filled, folder):
    make_ticket(folder, "backlog", "0004", "Fourth", "beta")
    pl = reimport(filled, folder)
    op = next(o for o in pl["operations"] if o["ref"] == "pm:project/beta")
    assert op["action"] == "update" and op["changed"] == ["x-brain"]
    assert filled.project("beta")["x-brain"]["ticket_count"] == 3


def test_source_owned_item_fields_update_and_local_fields_are_kept(filled, folder):
    st = filled
    st.item_set("brain:item/0001", {"tags": ["mine"], "due": "2027-02-02", "stage": "define", "effectivity": "high"}, HUMAN)
    st.item_set("brain:item/0001", {"ready": True}, HUMAN)
    make_ticket(folder, "backlog", "0001", "First, retitled upstream", "alpha", priority="P1", est_tokens=9000)
    pl = reimport(st, folder)
    got = st.get("brain:item/0001")
    assert got["title"] == "First, retitled upstream" and got["estimate"] == {"unit": "tokens", "value": 9000}  # source-owned: updated
    assert got["tags"] == ["mine"] and got["due"] == "2027-02-02" and got["stage"] == "define" and got["effectivity"] == "high"
    assert got["ready"] is True  # ready is local
    assert "x-pm" in got and set(got["x-pm"]["local_fields"]) >= {"tags", "due", "stage", "effectivity"}
    op = next(o for o in pl["operations"] if o["ref"] == "brain:item/0001")
    assert op["action"] == "update" and "title" in op["changed"]


def test_the_dry_run_says_kept_n_local_fields(filled, folder, capsys):
    st = filled
    st.item_set("brain:item/0002", {"task_type": "deep-work"}, HUMAN)
    st.item_set("brain:item/0002", {"project": "alpha"}, HUMAN)  # pinned: the source still says beta
    capsys.readouterr()
    assert cli.main(["import", str(folder), "--profile", "brain", "--allow-new-projects"]) == 0
    assert "kept 1 local field" in capsys.readouterr().out
    pl = importing.build_ticket_plan(st, folder, allow_new=True)
    op = next(o for o in pl["operations"] if o["ref"] == "brain:item/0002")
    assert op["kept"] == ["project"] and pl["kept_local"] == 1


def test_a_field_a_person_edited_on_a_mirrored_item_is_remembered_in_local_fields(filled, folder):
    st = filled
    st.item_set("brain:item/0003", {"kind": "chore"}, HUMAN)
    assert "kind" in st.get("brain:item/0003")["x-pm"]["local_fields"]
    reimport(st, folder)
    assert st.get("brain:item/0003")["kind"] == "chore"


def test_moving_a_mirrored_item_pins_it_and_an_import_does_not_move_it_back(filled, folder):
    st = filled
    st.item_set("brain:item/0002", {"project": "alpha"}, HUMAN)
    rec = st.get("brain:item/0002")
    assert rec["x-pm"]["project_pinned"] is True and "project" in rec["x-pm"]["local_fields"]
    reimport(st, folder)
    assert st.get("brain:item/0002")["project"] == "alpha"


def test_web_and_api_refuse_to_edit_a_source_owned_field_of_a_mirrored_item(filled):
    client = TestClient(app)
    sentence = "This ticket belongs to the brain."
    hint = "Change it with bin/tickets; the next sync brings the change here."
    r = client.patch("/api/v1/items/brain:item/0001", json={"title": "Changed here"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "READ_ONLY" and r.json()["error"]["message"] == sentence
    assert r.json()["error"]["hint"] == hint
    for field, value in (("status", "review"), ("priority", "P1"), ("blocked", "true")):
        r = client.post("/item/set", data={"ref": "brain:item/0001", "field": field, "value": value}, follow_redirects=False)
        assert r.status_code == 403 and sentence in r.text and "bin/tickets" in r.text, field
    assert client.patch("/api/v1/items/brain:item/0001", json={"due": "2027-03-03"}).status_code == 200  # a local field
    got = filled.get("brain:item/0001")
    assert got["title"] == "First" and got["status"] == "backlog" and got["due"] == "2027-03-03"


def test_the_cli_refuses_with_exit_8_and_a_native_item_is_unaffected(filled, capsys):
    assert cli.main(["item", "set", "0001", "status=review", "--as-human", "--yes", "--json"]) == 8
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "READ_ONLY"
    filled.project_new("mine", "Mine", HUMAN)
    own = filled.item_new("mine", "Own", HUMAN)["ref"]
    assert filled.item_set(own, {"title": "Own, edited", "priority": "P1"}, HUMAN)["title"] == "Own, edited"


def test_a_log_line_on_a_mirrored_item_is_kept_locally_and_survives_an_import(filled, folder):
    st = filled
    body_before = st.get("brain:item/0001")["body"]
    st.item_log("brain:item/0001", "checked the bench", HUMAN)
    rec = st.get("brain:item/0001")
    assert rec["body"] == body_before and "checked the bench" in rec["x-pm"]["log"][0]
    reimport(st, folder)
    assert "checked the bench" in st.get("brain:item/0001")["x-pm"]["log"][0]
    with pytest.raises(PMError):
        st.item_log("brain:item/0001", "   ", HUMAN)


def test_a_rules_change_alone_never_moves_an_item_that_is_already_filed(filled, folder):
    from pm import rules

    rules.set_alias(filled, HUMAN, "alpha", "beta")  # the rule now says alpha means beta
    pl = reimport(filled, folder)
    assert filled.get("brain:item/0001")["project"] == "alpha"
    assert pl["kept_local"] >= 1


def test_the_brains_own_ready_never_sets_ours_even_when_it_changes(filled, folder):
    make_ticket(folder, "backlog", "0001", "First", "alpha", ready="true")
    reimport(filled, folder)
    got = filled.get("brain:item/0001")
    assert got["x-brain"]["ready"] is True and got["ready"] is False


def test_reimport_is_idempotent_and_the_source_folder_is_untouched(filled, folder):
    h = tree_hash(folder)
    for _ in range(2):
        pl = reimport(filled, folder)
        assert pl["counts"]["create"] == 0 and pl["counts"]["update"] == 0
    assert tree_hash(folder) == h
