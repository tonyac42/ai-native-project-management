"""The remaining core record kinds (decision, note, artifact, prompt, dialogue, run) plus the view lens, item claiming,
the standard spec sections and the unattested marker. Written as a mixin so `Store` keeps one public surface.

Concepts used: a mixin class (behaviour shared by composition-free inheritance), a table-driven validator (rules as
data), content addressing (a blob is named by its SHA-256, so equal content is stored once) and magic-number sniffing.
"""

import hashlib
import json
import os
import re
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

from . import records
from .errors import Actor, PMError

MODES = ("contributor", "leader")
AUTONOMY = ("advise", "propose", "gated")
DECISION_LABELS = ("confirmed", "provisional", "proposed")
RUN_STATUSES = ("requested", "running", "submitted", "accepted", "rejected")
PROMPT_STATUSES = ("draft", "ready")
RETENTION = re.compile(r"^(keep|review-after:\d{4}-\d{2}-\d{2}|ephemeral:\d+)$")
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
# id prefix per kind; items keep plain zero-padded numbers, questions and gates have their own prefixes in the store.
PREFIX = {"decision": "D-", "note": "N-", "artifact": "A-", "prompt": "P-", "dialogue": "T-", "run": "R-"}

# Rules as data: required fields and enumerations for the kinds that have no JSON Schema yet.
RULES = {
    "decision": {"enums": {"label": DECISION_LABELS, "space": ("problem", "solution")}, "required": ["label"]},
    "note": {"enums": {"space": ("problem", "solution")}, "required": []},
    "artifact": {"enums": {}, "required": ["sha256", "media_type", "size", "filename"]},
    "prompt": {"enums": {"status": PROMPT_STATUSES}, "required": ["purpose"]},
    "dialogue": {"enums": {}, "required": []},
    "run": {"enums": {"status": RUN_STATUSES}, "required": ["agent", "item"]},
}


def check_fields(rec: dict) -> list[str]:
    """Return the field errors of a record of one of the kinds above (an empty list means valid)."""
    rule = RULES.get(rec.get("type"))
    if not rule:
        return []
    errs = [f"{k}: is required" for k in rule["required"] if rec.get(k) in (None, "")]
    for k, allowed in rule["enums"].items():
        if k in rec and rec[k] not in allowed:
            errs.append(f"{k}: {rec[k]!r} is not one of {', '.join(allowed)}")
    if rec.get("type") == "artifact":
        if not re.fullmatch(r"[0-9a-f]{64}", str(rec.get("sha256", ""))):
            errs.append("sha256: must be 64 hex characters")
        if not RETENTION.match(str(rec.get("retention", "keep"))):
            errs.append("retention: must be keep, review-after:<date> or ephemeral:<days>")
    return errs


def spec_status(body: str, outline: list[str]) -> dict:
    """Find the numbered spec sections ('## 3. Roadmap') in a body: which exist, their text, and which are missing."""
    found: dict[int, tuple[str, list[str]]] = {}
    cur = None
    for line in (body or "").splitlines():
        m = re.match(r"^##\s+(\d+)\.\s*(.*)$", line)
        if m and 1 <= int(m.group(1)) <= len(outline):
            cur = int(m.group(1))
            found[cur] = (m.group(2).strip(), [])
        elif line.startswith("## "):
            cur = None
        elif cur is not None:
            found[cur][1].append(line)
    sections = [{"number": n, "title": outline[n - 1], "present": n in found,
                 "text": "\n".join(found[n][1]).strip() if n in found else ""} for n in range(1, len(outline) + 1)]
    return {"sections": sections, "missing": [s["number"] for s in sections if not s["present"]]}


def sniff_media_type(data: bytes) -> str:
    """Name a file's type from its first bytes, never from its file name."""
    magic = [(b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"),
             (b"%PDF-", "application/pdf"), (b"PK\x03\x04", "application/zip"), (b"\x1f\x8b", "application/gzip"),
             (b"RIFF", "application/octet-stream")]
    for sig, mt in magic:
        if data.startswith(sig):
            return mt
    if data[:12].lstrip().startswith(b"<svg") or b"<svg" in data[:200]:
        return "image/svg+xml"
    try:
        data[:4096].decode("utf-8")
        return "text/plain"
    except UnicodeDecodeError:
        return "application/octet-stream"


def is_unattested(rec: dict) -> bool:
    """A readiness flag or gate decision that no web session vouched for (a hand edit, a CLI human, an API call).
    The marker is advice to the reviewer, not a block: a human confirms it with Store.attest."""
    xpm = rec.get("x-pm") or {}
    if xpm.get("attested") is True:
        return False
    if rec.get("type") == "item":
        return rec.get("ready") is True
    if rec.get("type") == "gate":
        return rec.get("status") in ("approved", "rejected")
    return False


class KindsMixin:
    """Methods added to Store. They rely on Store's lock, save, query, next_id and project."""

    # ---------- view lens ----------
    def _prefs_path(self) -> Path:
        return self.root / "config" / "prefs.json"

    def prefs(self) -> dict:
        f = self._prefs_path()
        try:
            return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        except (ValueError, OSError):
            return {}

    def mode(self) -> str:
        """The stored view lens: contributor (default) or leader. A preference for one user, not a permission."""
        m = self.prefs().get("mode")
        return m if m in MODES else "contributor"

    def set_mode(self, mode: str, actor: Actor) -> str:
        if mode not in MODES:
            raise PMError("USAGE", f"Mode must be one of {', '.join(MODES)}.")
        self.guard()
        with self.lock():
            prefs = {**self.prefs(), "mode": mode}
            records.atomic_write(self._prefs_path(), json.dumps(prefs, indent=2) + "\n")
            self.event(actor, "mode.set", None, {"mode": mode})
        return mode

    # ---------- standard spec ----------
    def project_spec(self, slug: str) -> dict:
        """The project body read as the standard ten-section spec: each section's text, and which numbers are missing."""
        from .lifecycle import SPEC_OUTLINE  # local import: lifecycle builds on the store

        return spec_status(self.project(slug).get("body") or "", SPEC_OUTLINE)

    # ---------- read-modify-write ----------
    def update(self, ref: str, change, actor: Actor, action: str = "record.update", detail=None) -> dict:
        """Read a record, apply `change(record)` and save it, all under one lock hold, so two writers never lose an update."""
        with self.lock():
            rec = self.get(ref)
            if rec is None:
                raise PMError("NOT_FOUND", f"No record {ref}.")
            result = change(rec)
            return self.save(result if isinstance(result, dict) else rec, actor, action, detail)

    # ---------- claiming ----------
    def item_claim(self, key: str, actor: Actor) -> dict:
        """Take an item for the caller. Allowed only when it is ready, not human-required, not blocked and still in the backlog;
        the check and the write happen under one lock hold so two claimers cannot both win."""
        with self.lock():
            rec = self.find_item(key)
            why = [n for n, bad in (("is not ready", not rec.get("ready")), ("needs a human", rec.get("human-required")),
                                    ("is blocked", rec.get("blocked")),
                                    (f"is already {rec.get('status')}", rec.get("status") != "backlog")) if bad]
            if why:
                raise PMError("CONFLICT", f"{rec['ref']} cannot be claimed: it " + " and ".join(why) + ".",
                              "Only ready, unblocked backlog items that do not need a human can be claimed.")
            return self.item_set(rec["ref"], {"assignee": actor.name, "status": "in-progress"}, actor, action="item.claim")

    # ---------- links and the next item ----------
    def item_link(self, key: str, rel: str, ref: str, actor: Actor) -> dict:
        """Add a link from an item to another record. The relation `depends_on` goes into the item's dependency list."""
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", rel or ""):
            raise PMError("VALIDATION", "A relation is lowercase words, for example depends_on.", details={"field": "rel"})
        if not re.fullmatch(r"([a-z0-9-]+:[a-z]+/)?[A-Za-z0-9-]+", ref or ""):
            raise PMError("VALIDATION", "A reference looks like pm:item/0007.", details={"field": "ref"})
        with self.lock():
            rec = self.find_item(key)
            if rel == "depends_on":
                deps = list(rec.get("depends_on") or [])
                if ref in deps:
                    return rec
                changes = {"depends_on": [*deps, ref]}
                return self.item_set(rec["ref"], changes, actor, action="item.link")
            links = list(rec.get("links") or [])
            if {"rel": rel, "ref": ref} in links:
                return rec
            rec["links"] = [*links, {"rel": rel, "ref": ref}]
            return self.save(rec, actor, "item.link", {"rel": rel, "ref": ref})

    def _dependency_done(self, dep: str) -> bool:
        try:
            return self.find_item(dep)["status"] == "done"
        except PMError:
            return False  # an unknown dependency is never treated as finished

    def item_next(self, project: str | None = None) -> dict | None:
        """The next eligible item: ready, not blocked, not human-required, every dependency done, status backlog or
        in-progress. Ordered by priority, then id."""
        rows = [i for i in self.items(project=project) if i.get("ready") and not i.get("blocked") and not i.get("human-required")
                and i.get("status") in ("backlog", "in-progress") and all(self._dependency_done(d) for d in i.get("depends_on") or [])]
        rows.sort(key=lambda i: (i.get("priority", "P2"), i["id"]))
        return rows[0] if rows else None

    # ---------- unattested marker ----------
    def unattested(self) -> list[dict]:
        """Items marked ready and gates decided without a web session behind them: [{ref, type, by, via}]."""
        out = []
        for t in ("item", "gate"):
            for r in self.query(t):
                if is_unattested(r):
                    x = r.get("x-pm") or {}
                    out.append({"ref": r["ref"], "type": t, "by": x.get("ready_by") or r.get("decided_by"),
                                "via": x.get("ready_via") or x.get("via") or "file"})
        return out

    def attest(self, ref: str, actor: Actor) -> dict:
        """A human confirms an unattested change from the web UI."""
        actor.require_human("Confirming a change", "Confirm it on the item or approvals page in the web UI.")

        def mark(rec):
            rec["x-pm"] = {**(rec.get("x-pm") or {}), "attested": True, "attested_by": actor.name}
        return self.update(ref, mark, actor, "record.attest")

    # ---------- simple kinds ----------
    def record_new(self, rtype: str, title: str, actor: Actor, project: str | None = None, **fields) -> dict:
        """Create a decision, note, prompt, dialogue or run. The id comes from a never-reused counter."""
        self.guard()
        if rtype not in PREFIX:
            raise PMError("USAGE", f"Cannot create a {rtype} this way.")
        title = (title or "").strip()
        if not title:
            raise PMError("VALIDATION", f"A {rtype} needs a title.")
        if project:
            self.project(project)
        rec = {"type": rtype, "id": self.next_id(rtype, PREFIX[rtype]), "source": "pm", "title": title[:300]}
        if project:
            rec["project"] = project
        rec.update({k: v for k, v in fields.items() if v not in (None, "")})
        if rtype == "note":
            rec.setdefault("zk_id", datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
        if rtype == "run":
            rec.setdefault("status", "requested")
        if rtype == "decision":
            rec.setdefault("date", rec.get("created", "")[:10] or date.today().isoformat())
        return self.save(rec, actor, f"{rtype}.create")

    def decision_new(self, title: str, label: str, actor: Actor, project: str | None = None, body: str = "",
                     supersedes: str | None = None, **fields) -> dict:
        """Record a decision with its confidence label. `supersedes` names an earlier decision, which is marked as replaced."""
        with self.lock():
            old = None
            if supersedes:
                old = self.get(supersedes if ":" in supersedes else f"pm:decision/{supersedes}")
                if not old:
                    raise PMError("NOT_FOUND", f"No decision {supersedes} to supersede.")
            rec = self.record_new("decision", title, actor, project, label=label, body=body,
                                  supersedes=old["ref"] if old else None, **fields)
            if old:
                old["superseded_by"] = rec["ref"]
                self.save(old, actor, "decision.superseded", rec["ref"])
            return rec

    def note_new(self, title: str, actor: Actor, body: str = "", tags: list[str] | None = None, space: str | None = None,
                 project: str | None = None, links: list | None = None, **fields) -> dict:
        return self.record_new("note", title, actor, project, body=body, tags=tags or None, space=space, links=links or None, **fields)

    def note_search(self, text: str = "", tags: list[str] | None = None) -> list[dict]:
        """Notes whose title, body or tags contain the text (case-insensitive) and that carry every named tag."""
        needle = (text or "").lower()
        want = set(tags or [])
        hits = []
        for n in self.query("note"):
            hay = " ".join([n.get("title", ""), n.get("body", ""), " ".join(n.get("tags") or [])]).lower()
            if needle in hay and want <= set(n.get("tags") or []):
                hits.append(n)
        return hits

    # ---------- artifacts ----------
    def _blob_path(self, sha: str) -> Path:
        return self.root / "archive" / sha[:2] / sha

    def artifact_put(self, data: bytes, filename: str, actor: Actor, tags: list[str] | None = None, caption: str = "",
                     retention: str = "keep", project: str | None = None) -> dict:
        """Archive bytes once by SHA-256 and record an artifact for them. The file is never executed or opened."""
        self.guard()
        if len(data) > MAX_ARTIFACT_BYTES:
            raise PMError("VALIDATION", f"An artifact is at most {MAX_ARTIFACT_BYTES // (1024 * 1024)} MB.")
        name = Path(str(filename).replace("\\", "/")).name or "unnamed"  # drop any directory part
        sha = hashlib.sha256(data).hexdigest()
        with self.lock():
            blob = self._blob_path(sha)
            if not blob.exists():
                blob.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=blob.parent, prefix=".tmp-")
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, blob)
            return self.record_new("artifact", name, actor, project, sha256=sha, media_type=sniff_media_type(data), size=len(data),
                                   filename=name, tags=tags or None, retention=retention, body=caption)

    def artifact_verify(self) -> dict:
        """Re-hash every archived blob: {checked, corrupt: [ref], missing: [ref]}."""
        bad, gone, n = [], [], 0
        for a in self.query("artifact"):
            n += 1
            blob = self._blob_path(a["sha256"])
            if not blob.exists():
                gone.append(a["ref"])
            elif hashlib.sha256(blob.read_bytes()).hexdigest() != a["sha256"]:
                bad.append(a["ref"])
        return {"checked": n, "corrupt": bad, "missing": gone}
