"""Adapter: a folder of ticket files laid out as <status>/<id>-<slug>.md with front matter
(id, title, status, priority, project, created, updated, assignee, ready, human-required, blocked,
depends_on, est_tokens). This is the 'brain' profile of the interchange format. Read-only: it never
writes to the folder it reads.

`scan` reads the files and says why any file was skipped. `read` adds the project rules (lifecycle 7.1) on top of
`scan` and returns a bundle header plus records. Field ownership for this source is declared in OWNED_ITEM_FIELDS.
"""

import fnmatch
import os
import re
import subprocess
from pathlib import Path

import yaml

from .. import FORMAT_VERSION, records, rules

NAMESPACE = "brain"
STATUS_FOLDERS = ("backlog", "needs-input", "in-progress", "review", "done")
# Item fields this source owns: an import may update them. Everything else on a mirrored item is local (lifecycle 5).
OWNED_ITEM_FIELDS = ("title", "status", "priority", "assignee", "depends_on", "estimate", "human-required", "blocked", "body",
                     "x-brain", "external_ids")
_ID = re.compile(r"^\d{1,6}$")
_BRACES = re.compile(r"^(id|title|project)\s*:.*\{\{.*\}\}", re.M)


def _ids(value) -> list[str]:
    if value in (None, ""):
        return []
    parts = value if isinstance(value, list) else str(value).split(",")
    return [f"{NAMESPACE}:item/{str(p).strip()}" for p in parts if str(p).strip()]


def load_map(path: str | None) -> dict:
    """Read a draft-style project map (aliases, projects). Kept so `--project-map` still works; see `pm rules import-map`."""
    if path and Path(path).is_file():
        return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return {}


def git_info(root: Path) -> dict:
    """Branch and short commit when the folder is inside a git working copy (read-only `git rev-parse`), else none.
    The environment variables PM_SOURCE_BRANCH and PM_SOURCE_COMMIT stand in when git cannot run here, for example
    inside a container that has no git: the host wrapper sets them."""
    out = {"branch": None, "commit": None}

    def run(*args: str) -> str | None:
        try:
            r = subprocess.run(["git", "-C", str(root), "rev-parse", *args], capture_output=True, text=True, timeout=5,
                               env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None

    out["branch"] = run("--abbrev-ref", "HEAD") or os.environ.get("PM_SOURCE_BRANCH") or None
    out["commit"] = run("--short", "HEAD") or os.environ.get("PM_SOURCE_COMMIT") or None
    return out


def _truthy(v) -> bool:
    return v is True or str(v).strip().lower() in ("true", "yes", "1")


def scan(root: str | Path, skip_files: list[str] | None = None) -> dict:
    """Read every Markdown file under the folder. Returns the tickets (one item record each, project not yet decided),
    the files skipped with a reason, and warnings. A file is not a ticket when its name matches a skip pattern, it is not
    directly inside a status folder, its front matter has no id or title, the id is not 1 to 6 digits, or id, title or
    project still holds an unrendered {{ }} (lifecycle 7.3). The folder name beats a disagreeing front matter status."""
    root = Path(root)
    patterns = skip_files if skip_files is not None else rules.DEFAULT_SKIP_FILES
    tickets: list[dict] = []
    skipped: list[dict] = []
    warnings: list[str] = []
    seen_ids: dict[str, str] = {}

    def skip(f: Path, reason: str) -> None:
        skipped.append({"file": str(f.relative_to(root)), "reason": reason})

    for f in sorted(root.rglob("*.md")):
        rel = f.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if any(fnmatch.fnmatch(f.name.lower(), pat.lower()) for pat in patterns):
            skip(f, "matches a skip pattern (template or example name)")
            continue
        if len(rel.parts) != 2 or rel.parts[0] not in STATUS_FOLDERS:
            skip(f, "not directly inside a status folder (" + ", ".join(STATUS_FOLDERS) + ")")
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        head = text.split("\n---", 1)[0] if text.startswith("---") else ""
        if _BRACES.search(head):  # checked on the raw text: an unquoted {{ID}} is not even valid YAML
            skip(f, "an unrendered {{ }} placeholder is still in id, title or project")
            continue
        try:
            fm = records.parse(text)
        except Exception as exc:
            skip(f, f"front matter cannot be read: {str(exc).splitlines()[0]}")
            continue
        if "id" not in fm or fm.get("id") in (None, "") or not str(fm.get("title") or "").strip():
            skip(f, "front matter has no id or no title")
            continue
        rid = str(fm["id"]).strip()
        if any("{{" in str(fm.get(k) or "") for k in ("id", "title", "project")):
            skip(f, "an unrendered {{ }} placeholder is still in id, title or project")
            continue
        if not _ID.fullmatch(rid):
            skip(f, f"the id {rid!r} is not 1 to 6 digits")
            continue
        if rid in seen_ids:
            skip(f, f"the id {rid} is already used by {seen_ids[rid]}")
            continue
        seen_ids[rid] = str(rel)
        folder = rel.parts[0]
        fm_status = str(fm.get("status") or "").strip()
        if fm_status and fm_status != folder:
            warnings.append(f"{rid}: front matter says {fm_status}, the folder says {folder}; using {folder}")
        est = fm.get("est_tokens")
        rec = {
            "pm_format": FORMAT_VERSION, "type": "item", "id": rid, "source": NAMESPACE, "ref": f"{NAMESPACE}:item/{rid}",
            "title": str(fm["title"]), "project": None, "kind": "task", "status": folder,
            "priority": fm.get("priority") or "P2", "assignee": fm.get("assignee") or None,
            "ready": False, "human-required": _truthy(fm.get("human-required")), "blocked": _truthy(fm.get("blocked")),
            "depends_on": _ids(fm.get("depends_on")), "created": str(fm.get("created") or ""),
            "updated": str(fm.get("updated") or ""), "external_ids": {NAMESPACE: rid},
            # The brain's own ready flag is information only: it never sets the app's ready (lifecycle 5, point 4).
            "x-brain": {"folder": folder, "file": f.name, "ready": _truthy(fm.get("ready")),
                        "project_raw": str(fm.get("project") or "").strip()},
            "body": fm.get("body", ""),
        }
        if isinstance(est, (int, float)) and not isinstance(est, bool):
            rec["estimate"] = {"unit": "tokens", "value": est}
        for k in ("created", "updated"):
            if not rec[k]:
                rec[k] = "1970-01-01"
        tickets.append(rec)
    return {"tickets": tickets, "skipped": skipped, "warnings": warnings,
            "source": {"kind": "ticket-folder", "namespace": NAMESPACE, "folder": str(root), **git_info(root)}}


def read(root: str | Path, project_map: dict | None = None, *, rules_doc: dict | None = None, exists: set[str] | None = None,
         tombstones: dict[str, dict] | None = None, interactive: bool = False, allow_new: bool = True,
         choices: dict | None = None, scanned: dict | None = None) -> tuple[dict, list[dict]]:
    """Scan the folder and decide each ticket's project with the import rules, returning (header, records).
    Called with only a folder it behaves as an unattended import with new plain-name projects allowed and no known
    projects; the store-aware entry point is `importing.build_ticket_plan`. The header's `x-import` entry carries what
    the review page shows: projects found, skipped files, warnings, blocking problems."""
    from .. import importing  # local import: importing builds on this module

    doc = rules.overlay_map(rules_doc or rules._empty(), NAMESPACE, project_map)
    cfg = rules.source_config(doc, NAMESPACE)
    scanned = scanned or scan(root, cfg["skip_files"])
    res = importing.resolve(NAMESPACE, scanned["tickets"], cfg, exists or set(), tombstones or {}, interactive=interactive,
                            allow_new=allow_new, choices=choices or {})
    header = {"pm_format": FORMAT_VERSION, "type": "bundle", "id": "bundle-ticket-folder", "source": NAMESPACE,
              "mode": "upsert", "description": "Ticket folder, read-only mirror",
              "x-import": {"source": scanned["source"], "projects_found": res["rows"], "skipped": scanned["skipped"],
                           "warnings": scanned["warnings"] + res["warnings"], "blocking": res["blocking"],
                           "tombstoned": res["tombstoned"], "interactive": interactive, "allow_new": allow_new}}
    return header, res["projects"] + res["items"]
