import pytest

from pm import api
from pm.errors import Actor
from pm.store import Store

HUMAN = Actor("tester", "human", "web")
AGENT = Actor("agent-x", "agent", "cli")


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("PM_REQUIRE_SENTINEL", raising=False)
    monkeypatch.delenv("PM_REQUIRE_SEPARATE_FS", raising=False)
    api.reset_store()
    s = Store()
    s.init(confirm=True)
    return s


@pytest.fixture()
def tickets(tmp_path):
    """A synthetic ticket folder (fictional content, as in the interchange spec examples)."""
    root = tmp_path / "tickets"
    (root / "backlog").mkdir(parents=True)
    (root / "needs-input").mkdir()
    (root / "backlog" / "0042-add-dark-mode.md").write_text(
        '---\nid: 0042\ntitle: "Add dark mode to the kitchen timer app"\nstatus: backlog\npriority: P2\nest_tokens: 15000\n'
        "project: kitchen-timer\ncreated: 2026-12-01\nupdated: 2026-12-10\nassignee:\nready: true\nhuman-required: false\n"
        "blocked: false\ndepends_on: 0040, 0041\n---\n\n# TICKET-0042\n\n## Goal\nTimer follows the system theme.\n")
    (root / "needs-input" / "0043-theme-api.md").write_text(
        "---\nid: 0043\ntitle: Pick a theme API\nstatus: needs-input\npriority: P1\nproject: kitchen-timer\n"
        "created: 2026-12-02\nupdated: 2026-12-02\nready: false\nhuman-required: true\nblocked: true\ndepends_on: \n---\n\nBody.\n")
    (root / "TEMPLATE.md").write_text("---\nid: 0000\ntitle: t\n---\n")
    return root
