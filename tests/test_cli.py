"""TICKET-0032: the pm command line as an interface an agent can learn from the program itself."""

import ast
import json
import re
import socket
from pathlib import Path

import jsonschema
import pytest

from pm import cli, interchange

ROOT = Path(__file__).resolve().parent.parent
EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍]")


def run(capsys, *argv, ok=0):
    """Run one pm command with --json, check the exit code, and return the parsed envelope (exactly one JSON document)."""
    capsys.readouterr()
    code = cli.main([*argv, "--json"])
    out = capsys.readouterr().out
    doc = json.loads(out)  # raises if stdout holds anything but one JSON document
    assert code == ok, (argv, code, doc)
    return doc


# ---------- self-discovery: a fresh agent learns the app from the app ----------
def test_a_fresh_agent_can_create_a_valid_item_and_bundle_from_help_alone(store, capsys, tmp_path):
    helpdoc = run(capsys, "help")["data"]
    names = {c["command"] for c in helpdoc["commands"]}
    assert {"item add", "import", "schema print", "example", "project new"} <= names
    assert helpdoc["exit_codes"]["4"] and helpdoc["envelope"]["failure"]["error"]["code"] == "GATE_HUMAN_ONLY"
    add = next(c for c in helpdoc["commands"] if c["command"] == "item add")
    assert {a["name"] for a in add["arguments"] if a["required"]} == {"project", "title"}

    assert "item" in run(capsys, "schema", "list")["data"] and "bundle" in run(capsys, "schema", "list")["data"]
    item_schema = run(capsys, "schema", "print", "item")["data"]
    example_item = run(capsys, "example", "item")["data"]
    jsonschema.validate(example_item, item_schema)  # the printed example satisfies the printed schema

    run(capsys, "project", "new", "demo", "--title", "Demo")
    made = run(capsys, "item", "add", "--project", "demo", "--title", example_item["title"], "--kind", example_item["kind"],
               "--priority", example_item["priority"])["data"]
    assert made["ready"] is False
    assert run(capsys, "schema", "validate", str(next(store.ws.rglob("0001-*.md"))))["data"]["valid"] is True

    # a bundle: print the example, change the names, write it as JSON lines, check it by dry run, then a human applies it
    capsys.readouterr()
    assert cli.main(["example", "bundle"]) == 0
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines[0]["type"] == "bundle" and all(interchange.validate_record(r) == [] for r in lines)
    jsonschema.validate(lines[0], run(capsys, "schema", "print", "bundle")["data"])
    f = tmp_path / "agent.pm-bundle.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    dry = run(capsys, "import", str(f), "--summary")["data"]
    assert dry["counts"]["create"] == 2 and dry["counts"]["invalid"] == 0 and dry["applied"] is None
    assert store.query("project", source="example-agent") == []  # a dry run wrote nothing
    run(capsys, "import", str(f), "--apply", ok=4)  # an agent cannot apply
    run(capsys, "import", str(f), "--apply", "--as-human", "--yes")
    imported = store.query("item", source="example-agent")
    assert len(imported) == 1 and imported[0]["ready"] is False


@pytest.mark.parametrize("rtype", interchange.example_types())
def test_example_prints_a_valid_record_of_every_type(store, capsys, rtype):
    data = run(capsys, "example", rtype)["data"]
    for rec in data if rtype == "bundle" else [data]:
        assert interchange.validate_record(rec) == []


def test_help_lists_every_registered_command_once(capsys):
    cmds = [c["command"] for c in run(capsys, "help")["data"]["commands"] if "arguments" in c]
    assert len(cmds) == len(set(cmds))
    for needed in ("init", "status", "doctor", "reindex", "mode", "project list", "project show", "project new", "project set",
                   "item list", "item show", "item add", "item set", "item move", "item claim", "item log", "item link", "item next",
                   "question ask", "question list", "question answer", "decision add", "import", "export", "schema list",
                   "schema print", "schema validate", "example", "events", "help"):
        assert needed in cmds, needed


# ---------- gates, through the CLI ----------
def test_agent_ready_true_exits_4_and_writes_nothing(store, capsys):
    run(capsys, "project", "new", "demo")
    run(capsys, "item", "add", "--project", "demo", "--title", "T")
    f = next(store.ws.rglob("0001-*.md"))
    before, events = f.read_bytes(), len(store.events(1000))
    for argv in (["item", "set", "0001", "ready=true"], ["item", "set", "0001", "title=Other", "ready=true"],
                 ["item", "move", "0001", "done"], ["item", "set", "0001", "status=done"]):
        doc = run(capsys, *argv, ok=4)
        assert doc["ok"] is False and doc["error"]["code"] == "GATE_HUMAN_ONLY" and doc["error"]["hint"]
    assert f.read_bytes() == before and len(store.events(1000)) == events


def test_item_add_always_creates_ready_false(store, capsys):
    run(capsys, "project", "new", "demo")
    assert run(capsys, "item", "add", "--project", "demo", "--title", "A")["data"]["ready"] is False
    assert run(capsys, "item", "add", "--project", "demo", "--title", "B", "--status", "review", "--tag", "x")["data"]["ready"] is False
    run(capsys, "item", "add", "--project", "demo", "--title", "C", "--status", "done", ok=4)
    run(capsys, "item", "add", "--project", "demo", "--title", "D", "--ready", ok=2)  # there is no such flag


def test_the_human_path_succeeds_and_is_marked_unattested(store, capsys):
    run(capsys, "project", "new", "demo")
    run(capsys, "item", "add", "--project", "demo", "--title", "T")
    r = run(capsys, "item", "set", "0001", "ready=true", "--as-human", "--yes", "--actor", "tony")
    assert r["data"]["ready"] is True and r["data"]["x-pm"]["attested"] is False
    assert [u["ref"] for u in run(capsys, "doctor")["data"]["unattested"]] == ["pm:item/0001"]


def test_environment_cannot_claim_the_human_class(store, capsys, monkeypatch):
    monkeypatch.setenv("PM_ACTOR_CLASS", "human")
    run(capsys, "project", "new", "demo")
    run(capsys, "item", "add", "--project", "demo", "--title", "T")
    doc = run(capsys, "item", "set", "0001", "ready=true", ok=4)
    assert doc["error"]["code"] == "GATE_HUMAN_ONLY"
    added = run(capsys, "item", "add", "--project", "demo", "--title", "U")
    assert any("PM_ACTOR_CLASS" in w for w in added["warnings"]) and added["data"]["ready"] is False


# ---------- attribution ----------
def test_every_write_records_actor_and_via_and_reports_event_ids(store, capsys):
    cmds = [
        ["project", "new", "demo", "--title", "Demo"],
        ["item", "add", "--project", "demo", "--title", "One"],
        ["item", "add", "--project", "demo", "--title", "Two"],
        ["item", "set", "0001", "priority=P1"],
        ["item", "move", "0001", "review"],
        ["item", "log", "0001", "checked it"],
        ["item", "link", "0001", "--rel", "depends_on", "--ref", "pm:item/0002"],
        ["item", "link", "0001", "--rel", "relates_to", "--ref", "pm:item/0002"],
        ["question", "ask", "Which format?", "--project", "demo"],
        ["decision", "add", "--title", "Plain files", "--label", "proposed", "--project", "demo"],
        ["note", "add", "--title", "Idea", "--tag", "a"],
        ["project", "log", "demo", "started"],
        ["mode", "leader"],
        ["gate", "request", "--project", "demo", "--title", "Look"],
    ]
    seen = []
    for argv in cmds:
        doc = run(capsys, *argv, "--actor", "bot-7")
        assert doc["events"], argv
        seen += doc["events"]
    logged = {e["id"]: e for e in store.events(1000)}
    for eid in seen:
        assert logged[eid]["actor"] == "bot-7" and logged[eid]["via"] == "cli" and logged[eid]["class"] == "agent"
    assert len(set(seen)) == len(seen)
    assert run(capsys, "status")["events"] == []  # a read reports no events


def test_pm_actor_environment_names_the_caller(store, capsys, monkeypatch):
    monkeypatch.setenv("PM_ACTOR", "claude-code")
    doc = run(capsys, "project", "new", "demo")
    assert store.events(1)[0]["actor"] == "claude-code" and doc["events"]


# ---------- exit codes and envelope ----------
def test_exit_codes_are_stable(store, capsys, monkeypatch):
    assert run(capsys, "item", "show", "9999", ok=5)["error"]["code"] == "NOT_FOUND"
    assert run(capsys, "item", "add", "--title", "no project", ok=2)["error"]["code"] == "USAGE"  # a missing flag is usage
    assert run(capsys, "nonsense", ok=2)["error"]["code"] == "USAGE"
    assert run(capsys, "item", "set", "0001", "status=review", ok=5)["error"]["code"] == "NOT_FOUND"
    run(capsys, "project", "new", "demo")
    run(capsys, "item", "add", "--project", "demo", "--title", "T")
    assert run(capsys, "item", "set", "0001", "status=sideways", ok=3)["error"]["code"] == "VALIDATION"
    assert run(capsys, "item", "claim", "0001", ok=6)["error"]["code"] == "CONFLICT"  # not ready
    monkeypatch.setenv("PM_REQUIRE_SENTINEL", "1")
    (store.root / ".pm-sentinel").unlink()
    assert run(capsys, "item", "add", "--project", "demo", "--title", "U", ok=7)["error"]["code"] == "STORAGE_GUARD"


def test_unexpected_failure_is_exit_1_with_the_same_envelope(store, capsys, monkeypatch):
    monkeypatch.setattr(cli, "c_status", lambda a: (_ for _ in ()).throw(RuntimeError("boom")))
    doc = run(capsys, "status", ok=1)
    assert doc["ok"] is False and doc["error"]["code"] == "ERROR" and "boom" in doc["error"]["message"]


def test_json_success_envelope_shape(store, capsys):
    doc = run(capsys, "status")
    assert set(doc) == {"ok", "data", "warnings", "events"} and doc["ok"] is True


# ---------- the commands themselves ----------
def test_claim_next_link_and_filters(store, capsys):
    run(capsys, "project", "new", "demo")
    for t, extra in (("Low", ["--priority", "P3"]), ("High", ["--priority", "P1"]), ("Needs first", ["--depends-on", "0002"])):
        run(capsys, "item", "add", "--project", "demo", "--title", t, *extra)
    assert run(capsys, "item", "next")["data"] is None
    for i in ("0001", "0002", "0003"):
        run(capsys, "item", "set", i, "ready=true", "--as-human", "--yes")
    assert run(capsys, "item", "next")["data"]["id"] == "0002"  # P1 first; 0003 waits for 0002
    run(capsys, "item", "claim", "0002", "--actor", "bot")
    assert run(capsys, "item", "next", "--project", "demo")["data"]["id"] == "0002"  # in-progress still counts
    run(capsys, "item", "set", "0002", "status=done", "--as-human", "--yes")
    assert run(capsys, "item", "next")["data"]["id"] == "0003"
    assert [i["id"] for i in run(capsys, "item", "list", "--assignee", "bot")["data"]] == ["0002"]
    assert [i["id"] for i in run(capsys, "item", "list", "--ready", "true", "--blocked", "false")["data"]] == ["0001", "0002", "0003"]
    run(capsys, "item", "link", "0001", "--rel", "depends_on", "--ref", "bad ref", ok=3)


def test_decision_note_archive_and_events_commands(store, capsys, tmp_path):
    d = run(capsys, "decision", "add", "--title", "Plain files", "--label", "confirmed")["data"]
    assert d["id"] == "D-0001"
    run(capsys, "decision", "add", "--title", "Never", "--label", "sure", ok=2)
    run(capsys, "note", "add", "--title", "Idea", "--body", "Alpha beta", "--tag", "x")
    assert [n["id"] for n in run(capsys, "note", "search", "alpha", "--tag", "x")["data"]] == ["N-0001"]
    f = tmp_path / "doc.txt"
    f.write_text("hello\n")
    a = run(capsys, "archive", "put", str(f), "--tag", "t")["data"]
    assert a["media_type"] == "text/plain"
    link = tmp_path / "link.txt"
    link.symlink_to(f)
    run(capsys, "archive", "put", str(link), ok=3)
    assert run(capsys, "archive", "verify")["data"]["corrupt"] == [] and len(run(capsys, "archive", "list")["data"]) == 1
    ev = run(capsys, "events", "tail", "--actor-filter", "agent", "--limit", "50")["data"]
    assert {e["action"] for e in ev} >= {"decision.create", "note.create", "artifact.create"}


def test_project_show_prints_the_ten_section_spec_and_mode_is_stored(store, capsys):
    run(capsys, "project", "new", "demo", "--outline")
    shown = run(capsys, "project", "show", "demo")["data"]
    assert len(shown["spec"]["sections"]) == 10 and shown["spec"]["missing"] == []
    assert run(capsys, "mode")["data"]["mode"] == "contributor"
    run(capsys, "mode", "leader")
    assert run(capsys, "mode")["data"]["mode"] == "leader"
    run(capsys, "mode", "boss", ok=2)


def test_doctor_quiet_prints_nothing_when_healthy(store, capsys):
    assert cli.main(["doctor", "--quiet"]) == 0
    assert capsys.readouterr().out == ""


def test_human_text_mode_still_works(store, capsys):
    assert cli.main(["project", "new", "demo"]) == 0
    assert "Created project demo" in capsys.readouterr().out
    assert cli.main(["item", "show", "9999"]) == 5
    assert "NOT_FOUND" in capsys.readouterr().err


# ---------- copy rule ----------
def all_help_texts() -> list[str]:
    out = [json.dumps(cli.c_help(None)[0]), cli.c_help(None)[1]]
    parser = cli.build_parser()

    def walk(p):
        out.append(p.format_help())
        for act in p._actions:
            if hasattr(act, "choices") and isinstance(act.choices, dict):
                for sp in act.choices.values():
                    walk(sp)
    walk(parser)
    return out


def test_no_exclamation_marks_or_emoji_in_cli_help(store):
    for text in all_help_texts():
        assert "!" not in text and not EMOJI.search(text), re.findall(r".{20}[!].{20}", text)[:3]


def test_no_exclamation_marks_or_emoji_in_cli_source_strings():
    tree = ast.parse((ROOT / "src/pm/cli.py").read_text())
    bad = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
           and ("!" in n.value.replace("!=", "") or EMOJI.search(n.value))]
    assert not bad, bad


def test_no_exclamation_marks_or_emoji_in_command_output(store, capsys, tmp_path):
    outputs = []
    for argv in (["project", "new", "demo"], ["item", "add", "--project", "demo", "--title", "T"], ["item", "set", "0001", "ready=true"],
                 ["item", "show", "9999"], ["status"], ["doctor"], ["item", "list"], ["example", "item"], ["schema", "list"],
                 ["question", "ask", "Why"], ["question", "list"], ["bogus"], ["item", "claim", "0001"], ["mode"]):
        cli.main(argv)
        cap = capsys.readouterr()
        outputs += [cap.out, cap.err]
        cli.main([*argv, "--json"])
        outputs.append(capsys.readouterr().out)
    for text in outputs:
        assert "!" not in text.replace("!=", "") and not EMOJI.search(text), text[:200]


# ---------- the agent snippet ----------
def snippet() -> str:
    spec = (ROOT / "docs/spec/agent-interface.md").read_text()
    return re.search(r"```\n(## Using the PM app.*?)```", spec, re.S).group(1)


@pytest.mark.parametrize("name", ["CLAUDE.md", "AGENTS.md"])
def test_agent_snippet_is_in_claude_and_agents_files(name):
    assert snippet() in (ROOT / name).read_text()


def test_every_command_in_the_snippet_exists(capsys):
    cmds = {c["command"] for c in run(capsys, "help")["data"]["commands"]}
    for words in re.findall(r"`pm ((?:[a-z]+ ?){1,2})", snippet()):
        parts = words.split()
        assert " ".join(parts[:2]) in cmds or parts[0] in cmds, words


def test_the_snippet_has_no_secrets_and_no_server_details():
    assert not re.search(r"(?i)token|password|/mnt|192\.168", snippet())


# ---------- safety (no network, nothing written outside the data directory) ----------
def test_cli_makes_no_network_calls_and_writes_nothing_outside_the_data_dir(store, capsys, tmp_path, monkeypatch):
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)

    def no_socket(*a, **k):
        raise AssertionError("the CLI opened a network socket")

    monkeypatch.setattr(socket, "socket", no_socket)
    run(capsys, "project", "new", "demo")
    run(capsys, "item", "add", "--project", "demo", "--title", "T")
    run(capsys, "item", "set", "0001", "priority=P1")
    run(capsys, "export", "--project", "demo")
    run(capsys, "doctor")
    run(capsys, "reindex")
    assert list(home.iterdir()) == [] and list(cwd.iterdir()) == []
