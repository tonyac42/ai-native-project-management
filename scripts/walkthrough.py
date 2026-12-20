"""The v0.2 acceptance walk-through (thirteen steps) run against a throwaway data directory.

Two drivers share one script: a TestClient driver (used by tests/test_walkthrough.py) and an HTTP driver that talks to a
real server on a loopback port and sends same-origin headers on every POST, as a browser would.
Usage:  PYTHONPATH=src python scripts/walkthrough.py [--http]
It never reads or writes any directory except the temporary one it creates.
"""

import contextlib
import hashlib
import io
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class Reply:
    """What a driver returns: the final status, the page text and the final path (after redirects)."""

    def __init__(self, status: int, text: str, path: str):
        self.status, self.text, self.path = status, text, path


class HttpDriver:
    """Plain urllib against a running server. Redirects are followed; POSTs carry Origin and Host as a browser sends them."""

    def __init__(self, base: str):
        self.base = base

    def _open(self, req):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return Reply(r.status, r.read().decode("utf-8", "replace"), urllib.parse.urlsplit(r.geturl()).path)
        except urllib.error.HTTPError as e:
            return Reply(e.code, e.read().decode("utf-8", "replace"), urllib.parse.urlsplit(e.geturl()).path)

    def get(self, path: str) -> Reply:
        return self._open(urllib.request.Request(self.base + path))

    def post(self, path: str, data: dict | list | None = None) -> Reply:
        body = urllib.parse.urlencode(data or {}, doseq=True).encode()
        return self._open(urllib.request.Request(self.base + path, data=body, headers={
            "Origin": self.base, "Content-Type": "application/x-www-form-urlencoded"}))


class ClientDriver:
    """The in-process TestClient, with the same interface."""

    def __init__(self, client):
        self.c = client

    def get(self, path: str) -> Reply:
        r = self.c.get(path)
        return Reply(r.status_code, r.text, r.url.path)

    def post(self, path: str, data: dict | list | None = None) -> Reply:
        r = self.c.post(path, data=data or {}, follow_redirects=True)
        return Reply(r.status_code, r.text, r.url.path)


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in Path(root).rglob("*") if p.is_file()):
        h.update(str(f.relative_to(root)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()


def make_folder(root: Path) -> None:
    """A synthetic ticket folder: plain names, one messy name, one project that will be trashed."""
    def t(folder, tid, title, project):
        d = root / folder
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{tid}-{title.lower().replace(' ', '-')}.md").write_text(
            f'---\nid: {tid}\ntitle: "{title}"\nstatus: {folder}\npriority: P2\nproject: "{project}"\ncreated: 2026-12-01\n'
            f"updated: 2026-12-02\nready: false\n---\n\n# TICKET-{tid}\n\n## Goal\nA fictional goal.\n")
    t("backlog", "0201", "Tune the kettle", "kitchen")
    t("backlog", "0202", "Water the beds", "garden")
    t("backlog", "0203", "Repaint the shed", "workshop")
    t("backlog", "0204", "Sharpen the shears", "Home / garden (2026)")
    t("backlog", "0205", "Old plan", "scrapyard")


def header_count(page: str, label: str) -> int:
    m = re.search(rf"{label} <b>(\d+)</b>", page)
    return int(m.group(1)) if m else -1


class Walk:
    def __init__(self, drv, cli, folder: Path):
        self.d, self.cli, self.folder, self.results = drv, cli, folder, []

    def step(self, n: int, name: str, fn) -> None:
        try:
            fn()
            self.results.append((n, name, True, ""))
        except Exception as e:  # noqa: BLE001 - a failed check is recorded, the walk goes on
            self.results.append((n, name, False, f"{type(e).__name__}: {e}"[:300]))

    def stage(self) -> str:
        """Stage the folder with the CLI (as an agent would) and return the review path."""
        out = self.cli(["import", str(self.folder), "--profile", "brain", "--stage"])
        m = re.search(r"/import/plans/(plan-[0-9A-Za-z-]+)", out)
        assert m, out[-300:]
        return m.group(0)

    def run(self) -> list:
        d, ok = self.d, lambda c, m="": (_ for _ in ()).throw(AssertionError(m)) if not c else None
        before = tree_hash(self.folder)

        def s1():
            p = d.get("/").text
            ok(d.get("/").status == 200 and "built-in method" not in p, "header text")
            ok(header_count(p, "Projects") == 0, "numbers shown")
        self.step(1, "Bridge header shows numbers", s1)

        def s2():
            r = d.post("/projects/new", {"title": "Learn sheet music", "module": "learning", "project_type": "skill"})
            ok(r.status == 200 and r.path == "/project/learn-sheet-music", r.path)
            ok("Scope" in r.text, "phases not shown")
        self.step(2, "New project with the Learning module", s2)

        def s3():
            for t in ("First lesson", "Second lesson", "Third lesson"):
                d.post("/project/learn-sheet-music/item", {"title": t, "estimate": "2", "estimate_unit": "h", "body": "Some **body** text."} if t == "First lesson" else {"title": t})
            ref = re.search(r"/item/(pm:item/[0-9]+)", d.get("/project/learn-sheet-music").text).group(1)
            page = d.get("/item/" + ref).text
            ok("First lesson" in page or "lesson" in page, "item page")
            r = d.post("/item/log", {"ref": ref, "text": "practised scales", "next": "/item/" + ref})
            ok("practised scales" in r.text, "log line")
            r = d.post("/item/ready", {"ref": ref, "value": "true", "next": "/item/" + ref})
            ok("Not ready" not in r.text and "Ready" in r.text, "ready")
            refs = re.findall(r"/item/(pm:item/[0-9]+)", d.get("/project/learn-sheet-music").text)
            other = next(x for x in refs if x != ref)
            r = d.post("/item/set", {"ref": other, "field": "status", "value": "review", "next": "/project/learn-sheet-music"})
            ok(r.status == 200 and "Review" in r.text, "move to review")
        self.step(3, "Three items, log, ready, review", s3)

        def s4():
            d.post("/project/learn-sheet-music/stage")
            ok(header_count(d.get("/").text, "Gates pending") == 1, "gate requested")
            a = d.get("/approvals").text
            ok("If you approve" in a, "approvals page")
            gid = re.search(r"/gate/([^/\"]+)/approve", a).group(1)
            d.post(f"/gate/{gid}/approve", {"reason": "scope looks right", "next": "/approvals"})
            ok(header_count(d.get("/").text, "Gates pending") == 0, "gate approved")
        self.step(4, "Gate requested and approved from Approvals", s4)

        state = {}

        def s5():
            plan = self.stage()
            page = d.get(plan).text
            ok("Home / garden (2026)" in page and "Choose..." in page and "disabled" in page, "messy name not flagged")
            key = re.search(r'name="key-(\d+)" value="Home / garden \(2026\)"', page).group(1)
            form = {f"key-{n}": v for n, v in re.findall(r'name="key-(\d+)" value="([^"]*)"', page)}
            form = {f"key-{n}": v for n, v in re.findall(r'name="key-(\d+)" value="([^"]*)"', page)}
            form[f"choice-{key}"] = "unsorted"
            r = d.post(plan + "/apply", form)
            ok(r.path == "/import/history", r.path)
            home = d.get("/").text
            ok("1 ticket has no project" in home, "banner")
        self.step(5, "Import: messy name to Unsorted, banner", s5)

        def s6():
            r = d.post("/project/unsorted/move", {"ref": "brain:item/0204", "to": "learn-sheet-music", "remember": "on"})
            ok(r.status == 200, str(r.status))
            page = d.get(self.stage()).text
            ok("alias" in page and "learn-sheet-music" in page, "alias not applied")
        self.step(6, "Sort with Remember, alias applied on re-check", s6)

        def s7():
            n = header_count(d.get("/").text, "Projects")
            d.post("/project/garden/hide", {"next": "/"})
            ok(header_count(d.get("/").text, "Projects") == n - 1, "count did not fall")
        self.step(7, "Hide a project, header count falls", s7)

        def s8():
            d.post("/projects/new", {"title": "Second skill", "module": "learning", "project_type": "skill"})
            d.post("/project/second-skill/stage")
            ok(header_count(d.get("/").text, "Gates pending") == 1, "gate not requested")
            r = d.post("/project/second-skill/archive", {"confirm": "1"})
            ok(r.status == 200, str(r.status))
            a = d.get("/approvals").text
            ok("second-skill" in a and "hidden or archived" in a, "gate not reachable")
        self.step(8, "Archive with a pending gate, gate reachable", s8)

        def s9():
            r = d.post("/project/workshop/merge", {"into": "kitchen"})
            ok(r.status == 200 and r.path == "/project/kitchen", r.path)
            t = d.get("/trash").text
            m = re.search(r"/trash/merges/([^/\"]+)/undo", t)
            ok(m is not None, "no undo offered")
            d.post(f"/trash/merges/{m.group(1)}/undo")
            ok("/project/workshop" in d.get("/projects?show=all").text, "workshop not back")
        self.step(9, "Merge and undo from Trash", s9)

        def s10():
            d.post("/project/scrapyard/trash", {"confirm": "scrapyard"})
            ok("/project/scrapyard" not in d.get("/projects?show=all").text, "not trashed")
            page = d.get(self.stage()).text
            ok("tombstoned" in page, "tombstone not shown")
            d.post("/settings/rules/remove", {"kind": "tombstone", "value": "scrapyard", "source": "brain"})
            plan = self.stage()
            page = d.get(plan).text
            ok("tombstoned" not in page and "scrapyard" in page, "project did not return as new")
            d.post(plan + "/apply", {})
            ok("/project/scrapyard" in d.get("/projects?show=all").text, "not recreated")
        self.step(10, "Trash, tombstone, remove it, project returns", s10)

        def s11():
            d.post("/settings/sample/load")
            ok("Remove sample data" in d.get("/settings").text, "not loaded")
            d.post("/settings/sample/remove")
            ok("Load sample data" in d.get("/settings").text, "not removed")
        self.step(11, "Sample data load and remove", s11)

        def s12():
            d.post("/settings/reindex")
            ok("0 unreadable" in d.get("/settings").text, "unreadable records")
        self.step(12, "Rebuild index, zero unreadable", s12)

        def s13():
            ok(tree_hash(self.folder) == before, "source folder changed")
        self.step(13, "Source folder byte-identical", s13)
        return self.results


def run_cli(argv: list) -> str:
    """Run a pm command in this process and return its output. The data directory comes from PM_DATA_DIR."""
    from pm import cli
    buf, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    if code not in (0, None):
        raise RuntimeError(f"pm {' '.join(argv)} exited {code}: {err.getvalue()[:200]}")
    return buf.getvalue()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    use_http = "--http" in sys.argv
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        data, folder = tmp / "data", tmp / "tickets"
        make_folder(folder)
        os.environ["PM_DATA_DIR"] = str(data)
        for v in ("PM_REQUIRE_SENTINEL", "PM_REQUIRE_SEPARATE_FS", "PM_PROXY_IDENTITY"):
            os.environ.pop(v, None)
        run_cli(["init", "--confirm-storage"])
        proc = None
        if use_http:
            port = free_port()
            proc = subprocess.Popen([sys.executable, "-c", f"from pm.cli import main; main(['serve','--host','127.0.0.1','--port','{port}'])"],
                                    env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            drv = HttpDriver(f"http://127.0.0.1:{port}")
            for _ in range(60):
                try:
                    if drv.get("/healthz").status == 200:
                        break
                except OSError:
                    time.sleep(0.5)
        else:
            from fastapi.testclient import TestClient
            from pm import api
            from pm.app import app
            api.reset_store()
            drv = ClientDriver(TestClient(app))
        try:
            results = Walk(drv, run_cli, folder).run()
        finally:
            if proc:
                proc.terminate()
                proc.wait(timeout=10)
    for n, name, good, detail in results:
        print(f"step {n:2} {'PASS' if good else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    return 0 if all(r[2] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
