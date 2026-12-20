"""TICKET-0052: the thirteen-step acceptance walk-through (S14) as a TestClient run on a temporary data directory."""

import importlib.util
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from pm import api
from pm.app import app

SCRIPT = Path(__file__).parents[1] / "scripts" / "walkthrough.py"


def load_script():
    spec = importlib.util.spec_from_file_location("walkthrough", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["walkthrough"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_thirteen_step_walkthrough(tmp_path, monkeypatch):
    wt = load_script()
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path / "data"))
    for v in ("PM_REQUIRE_SENTINEL", "PM_REQUIRE_SEPARATE_FS", "PM_PROXY_IDENTITY"):
        monkeypatch.delenv(v, raising=False)
    folder = tmp_path / "tickets"
    wt.make_folder(folder)
    wt.run_cli(["init", "--confirm-storage"])
    api.reset_store()
    results = wt.Walk(wt.ClientDriver(TestClient(app)), wt.run_cli, folder).run()
    assert [r[0] for r in results] == list(range(1, 14))
    failed = [r for r in results if not r[2]]
    assert not failed, failed
