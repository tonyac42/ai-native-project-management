"""File store with a rebuildable SQLite index.

Files (Markdown with front matter) are the source of truth. The SQLite index under
<data>/index/ is a cache: `reindex()` rebuilds it from the files at any time.
"""

import fcntl
import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import FORMAT_VERSION
from . import records
from .kinds import AUTONOMY, KindsMixin, check_fields
from .errors import Actor, PMError
from .modules import Registry, default_paths

ITEM_STATUSES = ["backlog", "needs-input", "in-progress", "review", "done", "dropped"]
SETTABLE = {
    "title", "status", "priority", "assignee", "ready", "human-required", "blocked", "stage", "tags", "due",
    "estimate", "kind", "task_type", "effectivity", "space", "depends_on", "body", "project", "thinking_tool",
}
# Fields of a mirrored item that the source owns while the mirror is read-only (lifecycle section 5). The rest are local.
SOURCE_OWNED_ITEM = {"title", "status", "priority", "assignee", "depends_on", "estimate", "human-required", "blocked", "body"}
SENTINEL = ".pm-sentinel"
_COLS = {"type", "project", "source", "status", "ready", "rid"}
PROJECT_FIELDS = {"title", "status", "autonomy", "method", "stage", "body", "module", "project_type", "group", "hidden"}
# Fields an agent may change on a project (lifecycle section 3); the others are human-only.
AGENT_PROJECT_FIELDS = {"hidden", "group", "body", "method"}
_HELD = threading.local()  # lock depth per lock file, per thread (makes the lock re-entrant)


def is_counted(p: dict) -> bool:
    """A project counts in the header and Bridge when it is active or paused, not hidden and not a system project."""
    return p.get("status") in ("active", "paused") and not p.get("hidden") and not p.get("system")


def is_mirrored(rec: dict) -> bool:
    """An item mirrored from a foreign system (not made in this app and not synthetic sample data)."""
    return rec.get("source", "pm") not in ("pm", "sample")


def read_only_message(rec: dict) -> tuple[str, str]:
    """The sentence a refused edit of a source-owned field shows (message, hint). The brain gets the wording of the spec."""
    src = rec.get("source", "pm")
    if src == "brain":
        return "This ticket belongs to the brain.", "Change it with bin/tickets; the next sync brings the change here."
    return f"This record belongs to {src}.", f"Change it in {src}; the next sync brings the change here."


def local_field(rec: dict, name: str) -> dict:
    """Return rec with `name` added to x-pm.local_fields so a later import will not overwrite it."""
    xpm = dict(rec.get("x-pm") or {})
    fields = list(xpm.get("local_fields") or [])
    if name not in fields:
        fields.append(name)
    rec["x-pm"] = {**xpm, "local_fields": fields}
    return rec


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store(KindsMixin):
    def __init__(self, data_dir: str | os.PathLike | None = None, registry: Registry | None = None):
        self.root = Path(data_dir or os.environ.get("PM_DATA_DIR") or "pm-data").resolve()
        self.ws = self.root / "workspace"
        self.index_path = self.root / "index" / "pm.sqlite"
        self.registry = registry or Registry(self._module_paths())
        self.emitted: list[str] = []  # ids of the events this object wrote, so a CLI call can report them

    def _module_paths(self) -> list[Path]:
        paths = default_paths()
        user = self.root / "modules"
        return paths + ([user] if user not in paths else [])

    # ---------- storage guard ----------
    def storage_check(self) -> dict:
        sentinel = (self.root / SENTINEL).exists()
        separate = None
        if self.root.exists():
            separate = os.stat(self.root).st_dev != os.stat("/").st_dev
        return {"data_dir": str(self.root), "sentinel": sentinel, "separate_filesystem": separate}

    def guard(self) -> None:
        chk = self.storage_check()
        if os.environ.get("PM_REQUIRE_SENTINEL") == "1" and not chk["sentinel"]:
            raise PMError("STORAGE_GUARD", "The storage sentinel is missing, so the data directory may not be the real drive.",
                          "Check the mount, then run: pm init --confirm-storage")
        if os.environ.get("PM_REQUIRE_SEPARATE_FS") == "1" and chk["separate_filesystem"] is False:
            raise PMError("STORAGE_GUARD", "The data directory shares a filesystem with the container root.",
                          "Mount the external drive before starting the app.")

    def init(self, confirm: bool = False) -> dict:
        if not confirm:
            raise PMError("USAGE", "Initialising storage needs --confirm-storage.",
                          "Verify the mount first, then pass --confirm-storage.")
        for d in (self.ws, self.root / "events", self.root / "index", self.root / "config"):
            d.mkdir(parents=True, exist_ok=True)
        s = self.root / SENTINEL
        if not s.exists():
            s.write_text("pm-app data directory sentinel\n")
        self.reindex()
        return self.storage_check()

    # ---------- index ----------
    def _conn(self) -> sqlite3.Connection:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(self.index_path, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute(
            "CREATE TABLE IF NOT EXISTS records (ref TEXT PRIMARY KEY, type TEXT, project TEXT, rid TEXT, source TEXT,"
            " status TEXT, ready INTEGER, path TEXT, updated TEXT, data TEXT)"
        )
        c.execute("CREATE INDEX IF NOT EXISTS ix_type_project ON records(type, project)")
        return c

    def _upsert(self, c: sqlite3.Connection, rec: dict, path: Path) -> None:
        c.execute(
            "INSERT OR REPLACE INTO records VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rec["ref"], rec["type"], rec.get("project") or (rec["id"] if rec["type"] == "project" else None), rec["id"],
             rec.get("source"), rec.get("status"), 1 if rec.get("ready") else 0, str(path.relative_to(self.ws)),
             rec.get("updated"), json.dumps(rec, default=str)),
        )

    @staticmethod
    def _read_record(p: Path) -> tuple[dict | None, str | None]:
        """Parse one record file: (record, None) or (None, reason it is not a readable record)."""
        try:
            rec = records.parse(p.read_text(encoding="utf-8"))
            if "type" not in rec or "id" not in rec:
                return None, "front matter has no type or no id"
            rec["id"] = str(rec["id"])
            rec["ref"] = records.ref_of(rec)
            return rec, None
        except Exception as exc:
            return None, (str(exc).splitlines() or [type(exc).__name__])[0][:200]

    def _index_file(self, c: sqlite3.Connection, p: Path) -> str | None:
        """Parse one record file into the index. Returns None on success, else the reason it is not a readable record
        (so a caller can report it instead of dropping it silently, draft review BUG-6)."""
        rec, why = self._read_record(p)
        if rec is not None:
            self._upsert(c, rec, p)
        return why

    def record_files(self) -> list[Path]:
        """Every record file in the workspace, sorted. The inbox is left out: what waits or was rejected there is not a record yet."""
        inbox = self.ws / "inbox"
        return sorted(p for p in self.ws.rglob("*.md") if inbox not in p.parents) if self.ws.exists() else []

    def unreadable(self) -> list[dict]:
        """Record files that cannot be read, without touching the index: [{path, message}] (used by `pm doctor`)."""
        out = []
        for p in self.record_files():
            _, why = self._read_record(p)
            if why:
                out.append({"path": str(p.relative_to(self.ws)), "message": why})
        return out

    def reindex_report(self) -> dict:
        """Rebuild the index from the files and say which files could not be read: {records, unreadable: [{path, message}]}."""
        self.ws.mkdir(parents=True, exist_ok=True)
        c = self._conn()
        n, bad = 0, []
        with c:
            c.execute("DELETE FROM records")
            for p in self.record_files():
                msg = self._index_file(c, p)
                if msg is None:
                    n += 1
                else:
                    bad.append({"path": str(p.relative_to(self.ws)), "message": msg})
        c.close()
        return {"records": n, "unreadable": bad}

    def reindex(self) -> int:
        """Rebuild the index and return how many records were indexed (see reindex_report for the unreadable ones)."""
        return self.reindex_report()["records"]

    def index_tree(self, folder: Path) -> int:
        """Add every record file under a folder to the index (used when a folder returns from the trash)."""
        c = self._conn()
        n = 0
        with c:
            for p in sorted(folder.rglob("*.md")):
                n += self._index_file(c, p) is None
        c.close()
        return n

    def drop_tree(self, folder: Path) -> int:
        """Remove the index rows of every record under a folder (used when a folder moves to the trash)."""
        rel = str(folder.relative_to(self.ws)).rstrip("/") + "/"
        c = self._conn()
        with c:
            cur = c.execute("DELETE FROM records WHERE substr(path, 1, ?) = ?", (len(rel), rel))
        c.close()
        return cur.rowcount

    # ---------- reads ----------
    def get(self, ref: str) -> dict | None:
        c = self._conn()
        row = c.execute("SELECT data FROM records WHERE ref=?", (ref,)).fetchone()
        c.close()
        return json.loads(row["data"]) if row else None

    def query(self, type: str, **where) -> list[dict]:
        sql, args = "SELECT data FROM records WHERE type=?", [type]
        for k, v in where.items():
            if v is None:
                continue
            if k not in _COLS:
                raise PMError("USAGE", f"Cannot filter by {k}.")
            sql += f" AND {k}=?"
            args.append(int(v) if k == "ready" else v)
        c = self._conn()
        rows = [json.loads(r["data"]) for r in c.execute(sql + " ORDER BY source, rid", args)]
        c.close()
        return rows

    def records_in_project(self, slug: str) -> list[dict]:
        """Every record that names a project, except the project record itself (an SQL filter on the index)."""
        c = self._conn()
        rows = [json.loads(r["data"]) for r in c.execute(
            "SELECT data FROM records WHERE project=? AND type!='project' ORDER BY type, source, rid", (slug,))]
        c.close()
        return rows

    def items(self, project: str | None = None, status: str | None = None, ready: bool | None = None,
              include_archived: bool = False) -> list[dict]:
        """Item query that honours project state: items of archived or hidden projects are left out unless asked for
        or unless a project is named explicitly (lifecycle section 2)."""
        rows = self.query("item", project=project, status=status, ready=ready)
        if project or include_archived:
            return rows
        quiet = {p["id"] for p in self.query("project") if p.get("status") == "archived" or p.get("hidden")}
        return [i for i in rows if i.get("project") not in quiet]

    def project(self, slug: str) -> dict:
        p = self.get(f"pm:project/{slug}") or next((x for x in self.query("project") if x["id"] == slug), None)
        if not p:
            raise PMError("NOT_FOUND", f"No project named {slug}.", "List projects with: pm project list")
        return p

    def find_item(self, key: str) -> dict:
        """Accept a full ref ('brain:item/0014') or a bare id ('0014', unique across sources)."""
        if ":" in key:
            rec = self.get(key)
            if rec:
                return rec
        else:
            hits = [i for i in self.query("item") if i["id"] == key.zfill(4 if key.isdigit() else 0)]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise PMError("CONFLICT", f"Id {key} exists in several sources.", "Use the full ref, for example pm:item/" + key)
        raise PMError("NOT_FOUND", f"No item {key}.", "List items with: pm item list")

    # ---------- writes ----------
    @contextmanager
    def lock(self):
        """Exclusive file lock (fcntl.flock) held for a whole read-modify-write. Re-entrant per thread: an
        inner call under an outer one does not lock again, so operations can call each other safely."""
        self.ws.mkdir(parents=True, exist_ok=True)
        key = str(self.ws / ".lock")
        held = getattr(_HELD, "depth", None)
        if held is None:
            held = _HELD.depth = {}
        if held.get(key):
            held[key] += 1
            try:
                yield
            finally:
                held[key] -= 1
            return
        fh = open(key, "a+")
        fcntl.flock(fh, fcntl.LOCK_EX)
        held[key] = 1
        try:
            yield
        finally:
            held[key] = 0
            fh.close()  # closing the descriptor releases the flock

    def _highest_used(self, prefix: str) -> int:
        """The largest number already used by a file of this id prefix, in the workspace or the trash. Used to
        restart a counter that was lost, so an id is never handed out twice."""
        rx = re.compile(rf"^{re.escape(prefix)}(\d+)-")
        best = 0
        for base in (self.ws, self.root / "trash"):
            for p in base.rglob("*.md") if base.exists() else []:
                m = rx.match(p.name)
                if m:
                    best = max(best, int(m.group(1)))
        return best

    def next_id(self, kind: str, prefix: str = "", width: int = 4) -> str:
        """Hand out the next id of a kind. The counter only moves forward, so deleting or trashing a record never frees its id."""
        self.guard()  # a missing drive must refuse before any counter moves
        with self.lock():
            f = self.ws / ".counters.json"
            try:
                data = json.loads(f.read_text()) if f.exists() else {}
            except ValueError:
                data = {}
            n = int(data[kind]) if kind in data else self._highest_used(prefix)
            n += 1
            data[kind] = n
            records.atomic_write(f, json.dumps(data))
            return f"{prefix}{n:0{width}d}"

    def _path_for(self, rec: dict) -> Path:
        t = rec["type"]
        if t == "project":
            return self.ws / "projects" / rec["id"] / "project.md"
        slug = records.slugify(rec.get("title") or rec["id"])
        stem = f"{rec['id']}-{slug}" if rec.get("source", "pm") == "pm" else f"{rec['source']}-{rec['id']}-{slug}"
        if t in ("item", "gate", "question") or (t == "decision" and rec.get("project")):
            return self.ws / "projects" / (rec.get("project") or "_unassigned") / f"{t}s" / f"{stem}.md"
        return self.ws / f"{t}s" / f"{stem}.md"

    def event(self, actor: Actor, action: str, ref: str | None = None, detail=None) -> str:
        eid = f"evt-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
        line = {"id": eid, "ts": now(), "actor": actor.name, "class": actor.cls, "via": actor.via, "action": action,
                "ref": ref, "detail": detail}
        d = self.root / "events"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / f"{datetime.now(timezone.utc):%Y-%m}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, default=str) + "\n")
        self.emitted.append(eid)
        return eid

    def events(self, limit: int = 50, actor: str | None = None, ref: str | None = None) -> list[dict]:
        """Newest events first, optionally only those of one actor or about one record ref."""
        out: list[dict] = []
        d = self.root / "events"
        for f in sorted(d.glob("*.jsonl"), reverse=True) if d.exists() else []:
            for ln in reversed(f.read_text(encoding="utf-8").splitlines()):
                e = json.loads(ln)
                if (actor is None or e["actor"] == actor) and (ref is None or e.get("ref") == ref):
                    out.append(e)
                if len(out) >= limit:
                    return out
        return out

    def save(self, rec: dict, actor: Actor, action: str, detail=None) -> dict:
        """Validate, write the file atomically, update the index, append an event. When a record's project
        changed, its file moves into the new project folder so trashing a folder takes the right records."""
        from .interchange import validate_record  # local import: interchange depends on store types

        self.guard()
        rec.setdefault("pm_format", FORMAT_VERSION)
        rec["id"] = str(rec["id"])
        rec.setdefault("source", "pm")
        rec["ref"] = records.ref_of(rec)
        rec.setdefault("created", now())
        rec["updated"] = rec.get("updated") if action.startswith("import") else now()
        rec["body"] = records.canonical_body(rec.get("body"))  # so a rebuilt index matches exactly
        errs = validate_record(rec) + check_fields(rec)
        if errs:
            raise PMError("VALIDATION", "Record failed validation.", details=errs)
        with self.lock():
            c = self._conn()
            row = c.execute("SELECT path FROM records WHERE ref=?", (rec["ref"],)).fetchone()
            path = self.ws / row["path"] if row else self._path_for(rec)
            old_path = None
            if row and rec["type"] != "project":
                parts = Path(row["path"]).parts
                if len(parts) >= 3 and parts[0] == "projects" and rec.get("project") and parts[1] != rec["project"]:
                    old_path, path = path, self.ws / "projects" / rec["project"] / Path(*parts[2:])
            records.atomic_write(path, records.dump(rec))
            if old_path is not None and old_path.exists():
                old_path.unlink()
            with c:
                self._upsert(c, rec, path)
            c.close()
            self.event(actor, action, rec["ref"], detail)
        return rec

    # ---------- domain operations ----------
    def project_new(self, slug: str, title: str, actor: Actor, module: str | None = None, project_type: str | None = None,
                    autonomy: str = "propose", body: str = "", method: str | None = None, group: str | None = None,
                    origin: dict | None = None, system: bool = False) -> dict:
        """Create a project. Validation (slug rules, module and type names, method, group) lives here so the CLI,
        the API and the web form all refuse the same input with the same message."""
        from . import lifecycle  # local import: lifecycle builds on the store

        self.guard()  # a missing drive is reported before any input problem
        if autonomy not in AUTONOMY:
            raise PMError("VALIDATION", f"Autonomy must be one of {', '.join(AUTONOMY)}.", details={"field": "autonomy"})
        title = (title or "").strip()
        if not 1 <= len(title) <= 100:
            raise PMError("VALIDATION", "A title is 1 to 100 characters.", details={"field": "title"})
        slug = records.slugify(slug, 40)
        with self.lock():
            lifecycle.check_new_slug(self, slug, system=system)
            pt = lifecycle.resolve_type(self, module, project_type)
            method = (method or "").strip() or None
            if method and method not in {m["id"] for m in self.registry.methods(pt["module"])}:
                raise PMError("VALIDATION", f"Method {method} is not offered by this module.", details={"field": "method"})
            group = lifecycle.clean_group(group)
            rec = {"type": "project", "id": slug, "source": "pm", "title": title, "slug": slug, "project_type": pt["id"],
                   "module": pt["module"], "method": method, "status": "active",
                   "stage": (pt["stages"][0]["id"] if pt.get("stages") else None), "autonomy": autonomy,
                   "hidden": False, "group": group, "system": bool(system), "origin": origin or {"kind": "manual"},
                   "body": body or ""}
            return self.save(rec, actor, "project.create")

    def _advise_check(self, project: dict | None, actor: Actor, what: str) -> None:
        """At autonomy `advise` agents may read and comment only, so a write other than a log line is refused for them."""
        if project and project.get("autonomy") == "advise" and not actor.is_human:
            raise PMError("GATE_HUMAN_ONLY", f"{what} is human-only while the project's autonomy is advise.",
                          "A human can do it, or raise the project's autonomy to propose.")

    def item_new(self, project: str, title: str, actor: Actor, **fields) -> dict:
        self.guard()  # a missing drive is reported before any input problem
        self._advise_check(self.project(project), actor, "Adding an item")
        rec = {"type": "item", "id": self.next_id("item"), "source": "pm", "title": title, "project": project,
               "kind": fields.pop("kind", None) or "task", "status": "backlog", "priority": "P2", "ready": False,
               "human-required": False, "blocked": False, "body": fields.pop("body", "") or ""}
        rec["status"] = fields.pop("status", None) or "backlog"
        for k, v in fields.items():
            if v not in (None, ""):
                rec[k] = v
        if rec["status"] == "done":
            actor.require_human("Creating an item as done", "A human can mark it done in the web UI.")
        return self.save(rec, actor, "item.create")

    def item_set(self, key: str, changes: dict, actor: Actor, action: str | None = None) -> dict:
        """Change item fields under the lock. Moving an item to another project (field `project`) is an
        item.move event; for a mirrored item it is pinned so an import will not move it back."""
        for k in changes:
            if k not in SETTABLE:
                raise PMError("USAGE", f"Field {k} cannot be set this way.", "Settable: " + ", ".join(sorted(SETTABLE)))
        if changes.get("ready") is True:
            actor.require_human("Setting ready=true", "A human can set it on the project page or with: pm item set <id> ready=true --as-human")
        if changes.get("status") == "done":
            actor.require_human("Moving an item to done", "Move it to review; a human marks it done.")
        if "status" in changes and changes["status"] not in ITEM_STATUSES:
            raise PMError("VALIDATION", f"Status must be one of {', '.join(ITEM_STATUSES)}.")
        with self.lock():
            rec = self.find_item(key)
            self._advise_check(self.get(f"pm:project/{rec.get('project')}"), actor, "Changing an item")
            if is_mirrored(rec):
                owned = sorted(k for k in changes if k in SOURCE_OWNED_ITEM and rec.get(k) != changes[k])
                if owned:  # the adapter is a read-only mirror: its fields change at the source, not here
                    raise PMError("READ_ONLY", *read_only_message(rec), details={"fields": owned})
            moving = "project" in changes and changes["project"] != rec.get("project")
            if "project" in changes and not moving:
                changes = {k: v for k, v in changes.items() if k != "project"}
            if moving:
                self._move_item(rec, changes["project"], actor)
            rec.update({k: v for k, v in changes.items() if k != "project"})
            if is_mirrored(rec):  # a local edit of a mirrored item is remembered so an import keeps it
                for k in changes:
                    if k not in ("project", "ready"):
                        local_field(rec, k)
            if changes.get("ready") is True:
                rec["x-pm"] = {**rec.get("x-pm", {}), "ready_by": actor.name, "ready_via": actor.via,
                               "attested": actor.via == "web"}
            return self.save(rec, actor, action or ("item.move" if moving else "item.update"), list(changes))

    def _move_item(self, rec: dict, target: str, actor: Actor) -> None:
        """Re-home an item record in memory: checks the target, clears a stage the target lacks, pins a mirrored item."""
        from . import lifecycle

        if is_mirrored(rec):
            actor.require_human("Moving a mirrored item", "Mirrored items belong to their source; a human moves them in the web UI.")
        if target == "unsorted":
            lifecycle.ensure_unsorted(self, actor)
        dest = self.project(target)
        rec["project"] = dest["id"]
        if rec.get("stage") and rec["stage"] not in {x["id"] for x in self.registry.stages(dest)}:
            rec.pop("stage")
        if is_mirrored(rec):
            rec["x-pm"] = {**(rec.get("x-pm") or {}), "project_pinned": True}
            local_field(rec, "project")

    def item_log(self, key: str, text: str, actor: Actor) -> dict:
        if not text.strip():
            raise PMError("VALIDATION", "A log line needs some text.")
        with self.lock():
            rec = self.find_item(key)
            if is_mirrored(rec):
                # The body belongs to the source and the next import would replace it, so a line written here is kept
                # in x-pm.log, which an import never touches. The item page shows both.
                xpm = dict(rec.get("x-pm") or {})
                xpm["log"] = [*(xpm.get("log") or []), f"{now()[:10]} {actor.name}: {text.strip()}"]
                rec["x-pm"] = xpm
            else:
                rec["body"] = _append_log(rec.get("body") or "", text, actor)
            return self.save(rec, actor, "item.log")

    # ---------- questions (the Inbox) ----------
    def questions(self, status: str | None = None) -> list[dict]:
        """Question records, newest first; filter by status open or answered."""
        rows = [q for q in self.query("question") if status is None or q.get("status") == status]
        return sorted(rows, key=lambda q: q.get("created") or "", reverse=True)

    def question_new(self, title: str, actor: Actor, project: str | None = None, body: str = "", about: str | None = None) -> dict:
        """Ask a question that waits in the Inbox. Any actor may ask; only a human answers."""
        title = (title or "").strip()
        if not title:
            raise PMError("VALIDATION", "A question needs some text.")
        if project:
            self.project(project)
        rec = {"type": "question", "id": self.next_id("question", "Q-"), "source": "pm", "title": title[:300], "status": "open",
               "asked_by": actor.name, "answer": None, "body": body or ""}
        if project:
            rec["project"] = project
        if about:
            rec["links"] = [{"rel": "about", "ref": about}]
        return self.save(rec, actor, "question.create")

    def question_answer(self, qid: str, answer: str, actor: Actor) -> dict:
        """Record the answer to a question (human only). A second answer is refused so a decision is not silently replaced."""
        actor.require_human("Answering a question", "Answer it in the Inbox page, or: pm question answer <id> \"...\" --as-human --yes")
        if not (answer or "").strip():
            raise PMError("VALIDATION", "An answer needs some text.")
        with self.lock():
            q = self.get(f"pm:question/{qid}")
            if not q:
                raise PMError("NOT_FOUND", f"No question {qid}.", "List questions with: pm question list")
            if q.get("status") == "answered":
                raise PMError("CONFLICT", f"Question {qid} is already answered.")
            q.update(status="answered", answer=answer.strip(), answered_by=actor.name, answered=now())
            return self.save(q, actor, "question.answer")

    def gates(self, project: str | None = None, status: str | None = None) -> list[dict]:
        return self.query("gate", project=project, status=status)

    def gate_request(self, project: str, title: str, actor: Actor, stage: str | None = None, evidence=None, body: str = "") -> dict:
        self.project(project)
        rec = {"type": "gate", "id": self.next_id("gate", "G-"), "source": "pm", "title": title, "project": project,
               "stage": stage, "status": "pending", "requested_by": actor.name, "decided_by": None,
               "evidence": evidence or [], "body": body}
        return self.save(rec, actor, "gate.request")

    def gate_decide(self, gate_id: str, approve: bool, actor: Actor, reason: str | None = None) -> dict:
        actor.require_human("Approving or rejecting a gate", "Use the Project page in the web UI, or: pm gate approve <id> --as-human")
        with self.lock():  # read, decide and write as one step so two deciders cannot both win
            g = self.get(f"pm:gate/{gate_id}")
            if not g:
                raise PMError("NOT_FOUND", f"No gate {gate_id}.")
            if g["status"] != "pending":
                raise PMError("CONFLICT", f"Gate {gate_id} is already {g['status']}.")
            g.update(status="approved" if approve else "rejected", decided_by=actor.name, decided=now())
            if (reason or "").strip():  # an optional note; kept on the record, not in the event, so events stay identical
                g["decision_reason"] = reason.strip()[:500]
            g["x-pm"] = {"attested": actor.via == "web", "via": actor.via}
            self.save(g, actor, "gate.approve" if approve else "gate.reject")
            if approve and g.get("stage"):
                p = self.project(g["project"])
                if p.get("stage") == g["stage"]:
                    self._advance(p, actor)
            return g

    def _advance(self, p: dict, actor: Actor) -> dict:
        ids = [s["id"] for s in self.registry.stages(p)]
        cur = p.get("stage")
        if cur in ids and ids.index(cur) + 1 < len(ids):
            p["stage"] = ids[ids.index(cur) + 1]
        elif cur in ids:
            p["status"] = "done"
        return self.save(p, actor, "project.stage", p.get("stage"))

    def stage_next(self, slug: str, actor: Actor) -> dict:
        """Advance a project's stage. A human-gated stage first needs an approved gate: one is requested."""
        with self.lock():
            p = self.project(slug)
            stages = {s["id"]: s for s in self.registry.stages(p)}
            cur = stages.get(p.get("stage"))
            if cur and cur.get("gate") == "human":
                pend = [g for g in self.gates(slug, "pending") if g.get("stage") == cur["id"]]
                if pend:
                    return {"gate": pend[0], "advanced": False}
                g = self.gate_request(slug, f"Exit of stage: {cur['title']}", actor, cur["id"],
                                      body="Exit criteria:\n" + "\n".join(f"- [ ] {c}" for c in cur.get("exit", [])))
                return {"gate": g, "advanced": False}
            return {"project": self._advance(p, actor), "advanced": True}

    def project_set(self, slug: str, changes: dict, actor: Actor, dry_run: bool = False) -> dict:
        """Edit project fields under the lock. Changing module or project_type maps the current stage onto the
        new type (see lifecycle.plan_project_set). Edited fields are recorded in x-pm.local_fields. With dry_run
        nothing is written and the plan is returned."""
        from . import lifecycle

        with self.lock():
            p = self.project(slug)
            plan = lifecycle.plan_project_set(self, p, changes)
            if dry_run:  # a preview changes nothing, so any actor may ask for it
                return plan
            lifecycle.check_project_set_gate(p, plan["changes"], actor)
            if not plan["changed"]:
                return p
            p.update(plan["changes"])
            for k in plan["changed"]:
                local_field(p, k)
            return self.save(p, actor, "project.update", plan["changed"])

    def project_log(self, slug: str, text: str, actor: Actor) -> dict:
        """Append a dated line to the project's own narrative (a Log section in its body)."""
        if not text.strip():
            raise PMError("VALIDATION", "A note needs some text.")
        with self.lock():
            p = self.project(slug)
            p["body"] = _append_log(p.get("body") or "", text.strip(), actor)
            return self.save(p, actor, "project.log")

    # ---------- summaries ----------
    def project_summary(self, p: dict) -> dict:
        items = self.query("item", project=p["id"])
        counts = {s: 0 for s in ITEM_STATUSES}
        for i in items:
            counts[i["status"]] = counts.get(i["status"], 0) + 1
        stages = self.registry.stages(p)
        return {**{k: v for k, v in p.items() if k != "body"}, "counts": counts, "total": len(items),
                "pending_gates": len(self.gates(p["id"], "pending")), "stage_count": len(stages),
                "ready_count": sum(1 for i in items if i.get("ready"))}

    def status(self) -> dict:
        """Counts for the header and the API. `projects` and `items` are raw totals (the API keeps them);
        the counted_* and open_* fields apply the project-state rules of lifecycle section 2."""
        items = self.query("item")
        by = {}
        for i in items:
            by[i["status"]] = by.get(i["status"], 0) + 1
        projects = self.query("project")
        counted = {p["id"] for p in projects if is_counted(p)}
        gates = self.gates(None, "pending")
        ev = self.events(1)
        return {"projects": len(projects), "items": len(items), "items_by_status": by,
                "pending_gates": len(gates), "last_event": ev[0] if ev else None,
                "counted_projects": len(counted),
                "hidden_projects": sum(1 for p in projects if not p.get("system") and (p.get("hidden") or p.get("status") == "archived")),
                "open_items": sum(1 for i in items if i["project"] in counted and i["status"] not in ("done", "dropped")),
                "counted_pending_gates": sum(1 for g in gates if g.get("project") in counted),
                "storage": self.storage_check(), "module_errors": self.registry.errors,
                "modules": [m["id"] for m in self.registry.summary()]}


def _append_log(body: str, text: str, actor: Actor) -> str:
    """Add '- <date> <actor>: <text>' to a body's '## Log' section, creating the section when missing."""
    if "## Log" not in body:
        body = body.rstrip() + "\n\n## Log\n"
    return body.rstrip() + f"\n- {now()[:10]} {actor.name}: {text}\n"
