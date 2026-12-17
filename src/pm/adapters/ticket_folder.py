"""Adapter: a folder of ticket files laid out as <status>/<id>-<slug>.md with front matter
(id, title, status, priority, project, created, updated, assignee, ready, human-required, blocked,
depends_on, est_tokens). This is the 'brain' profile of the interchange format. Read-only: it never
writes to the folder it reads.

Optional project map (YAML, kept outside the repo), applied per raw project string:
    aliases: {"raw project string": "slug"}
    projects: {slug: {title: "...", module: software, project_type: autopilot}}
"""

from pathlib import Path

import yaml

from .. import FORMAT_VERSION, records

NAMESPACE = "brain"


def _ids(value) -> list[str]:
    if value in (None, ""):
        return []
    parts = value if isinstance(value, list) else str(value).split(",")
    return [f"{NAMESPACE}:item/{str(p).strip()}" for p in parts if str(p).strip()]


def load_map(path: str | None) -> dict:
    if path and Path(path).is_file():
        return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return {}


def read(root: str | Path, project_map: dict | None = None) -> tuple[dict, list[dict]]:
    root = Path(root)
    pmap = project_map or {}
    aliases, overrides = pmap.get("aliases", {}), pmap.get("projects", {})
    items: list[dict] = []
    raw_titles: dict[str, str] = {}
    for f in sorted(root.glob("*/*.md")):
        if f.name.upper().startswith("TEMPLATE"):
            continue
        fm = records.parse(f.read_text(encoding="utf-8"))
        if "id" not in fm or "title" not in fm:
            continue
        raw = str(fm.get("project") or "unassigned")
        slug = aliases.get(raw) or records.slugify(raw, 40)
        raw_titles.setdefault(slug, raw)
        rid = str(fm["id"])
        est = fm.get("est_tokens")
        rec = {
            "pm_format": FORMAT_VERSION, "type": "item", "id": rid, "source": NAMESPACE, "ref": f"{NAMESPACE}:item/{rid}",
            "title": str(fm["title"]), "project": slug, "kind": "task", "status": fm.get("status") or f.parent.name,
            "priority": fm.get("priority") or "P2", "assignee": fm.get("assignee") or None,
            "ready": False, "human-required": bool(fm.get("human-required")), "blocked": bool(fm.get("blocked")),
            "depends_on": _ids(fm.get("depends_on")), "created": str(fm.get("created") or ""),
            "updated": str(fm.get("updated") or ""), "external_ids": {NAMESPACE: rid},
            "x-brain": {"folder": f.parent.name, "file": f.name}, "body": fm.get("body", ""),
        }
        if isinstance(est, (int, float)) and not isinstance(est, bool):
            rec["estimate"] = {"unit": "tokens", "value": est}
        for k in ("created", "updated"):
            if not rec[k]:
                rec[k] = "1970-01-01"
        items.append(rec)
    projects = []
    for slug, raw in sorted(raw_titles.items()):
        o = overrides.get(slug, {})
        n = sum(1 for i in items if i["project"] == slug)
        projects.append({
            "pm_format": FORMAT_VERSION, "type": "project", "id": slug, "source": "pm", "ref": f"pm:project/{slug}",
            "slug": slug, "title": o.get("title") or raw, "status": "active", "autonomy": "propose",
            "module": o.get("module"), "project_type": o.get("project_type") or "generic",
            "created": "1970-01-01", "updated": "1970-01-01", "external_ids": {NAMESPACE: slug},
            "x-brain": {"ticket_count": n}, "body": f"Populated from a ticket folder ({n} ticket{'s' if n != 1 else ''}). "
            "Statuses and priorities are the ticket system's; local readiness and gates are decided here.\n",
        })
    header = {"pm_format": FORMAT_VERSION, "type": "bundle", "id": "bundle-ticket-folder", "source": NAMESPACE,
              "mode": "upsert", "description": "Ticket folder, read-only mirror"}
    return header, projects + items
