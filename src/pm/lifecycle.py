"""Project lifecycle: slug rules, hide, archive, trash, restore, merge with undo, bulk actions and list filters.

Every function takes the store and an Actor, so the CLI, the API and the web UI call the same code (the
"one core, three front ends" design). Operations that read then write run under `Store.lock()` so two
writers cannot lose an update. Nothing here reads or writes a source system: only the app's own copy changes.
"""

import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import records, rules
from .errors import Actor, PMError
from .modules import GENERIC_TYPE
from .store import AGENT_PROJECT_FIELDS, PROJECT_FIELDS, Store, is_counted, is_mirrored, local_field, now

RESERVED = ("unsorted", "new", "cleanup", "trash", "api", "static", "export")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
PROJECT_STATUSES = ("active", "paused", "done", "archived")
AUTONOMY = ("advise", "propose", "gated")
SHOW_FILTERS = ("active", "all", "paused", "finished", "archived", "hidden", "waiting")
TRASHED_MESSAGE = "A trashed project already uses this name. Restore it, or choose another."
SOURCE_NOTE = "The tickets in the source system are not changed."


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# ---------- slug and field rules ----------
def check_new_slug(st: Store, slug: str, system: bool = False) -> None:
    """Refuse a slug that is malformed, reserved, taken, or held by a trashed project (regular expressions)."""
    if not SLUG_RE.fullmatch(slug):
        raise PMError("VALIDATION", "A slug uses lowercase letters, digits and hyphens, 2 to 40 characters, and starts with a letter or digit.",
                      details={"field": "slug"})
    if slug in RESERVED and not system:
        raise PMError("VALIDATION", f"{slug} is a reserved name. Choose another.", details={"field": "slug"})
    if any(p["id"] == slug for p in st.query("project")):
        raise PMError("CONFLICT", f"Project {slug} already exists.", "Choose another slug.", details={"field": "slug"})
    if slug in trashed_slugs(st):
        raise PMError("CONFLICT", TRASHED_MESSAGE, "See the Trash page, or: pm trash list", details={"field": "slug", "trash": True})


def clean_group(group) -> str | None:
    """Normalise a group label: stripped, empty becomes None, 60 characters at most, one line."""
    g = " ".join(str(group or "").split())
    if len(g) > 60:
        raise PMError("VALIDATION", "A group is 60 characters or fewer.", details={"field": "group"})
    return g or None


def resolve_type(st: Store, module: str | None, ptype: str | None) -> dict:
    """Find the project type for a module and type name, rejecting unknown names instead of falling back."""
    module = module or None
    if module is None:
        if ptype in (None, "", "generic"):
            return GENERIC_TYPE
        raise PMError("VALIDATION", f"Project type {ptype} needs a module.", details={"field": "project_type"})
    if module not in st.registry.modules:
        raise PMError("VALIDATION", f"Module {module} is not installed.", details={"field": "module"})
    if not ptype:
        options = [pt for pt in st.registry.project_types() if pt["module"] == module]
        if not options:
            raise PMError("VALIDATION", f"Module {module} offers no project types.", details={"field": "project_type"})
        return options[0]
    pt = st.registry.find_type(module, ptype)
    if pt is None:
        raise PMError("VALIDATION", f"Module {module} has no project type {ptype}.", details={"field": "project_type"})
    return pt


SPEC_OUTLINE = [
    "Purpose and mission", "Decisions", "Roadmap", "Dependencies", "Open questions", "Resources needed",
    "Hands-on work only a person can do", "Facts about existing systems", "Current state and continuation point",
    "Appendix: original requirements",
]


def starting_body(description: str = "", outline: bool = False) -> str:
    """Build a new project's body: a starting paragraph, then optionally the ten section headings of the spec outline."""
    parts = [description.strip()] if description.strip() else []
    if outline:
        parts += [f"## {n}. {t}\n" for n, t in enumerate(SPEC_OUTLINE, 1)]
    return "\n\n".join(parts).rstrip() + ("\n" if parts else "")


def _agent_ok(p: dict, actor: Actor, what: str) -> None:
    """An agent may not hide or archive a project whose autonomy is advise (only humans decide there)."""
    if not actor.is_human and p.get("autonomy") == "advise":
        raise PMError("GATE_HUMAN_ONLY", f"{what} is human-only while the project's autonomy is advise.",
                      "A human can do it, or raise the project's autonomy to propose.")


def plan_project_set(st: Store, p: dict, changes: dict) -> dict:
    """Validate a field change and compute its effect with no change to disk: the normalised changes, which fields actually
    change, and (for module or type changes) the stage mapping from lifecycle section 3."""
    bad = [k for k in changes if k not in PROJECT_FIELDS]
    if bad:
        raise PMError("USAGE", f"Field {bad[0]} cannot be set on a project.", "Settable: " + ", ".join(sorted(PROJECT_FIELDS)))
    norm: dict = {}
    if "title" in changes:
        t = str(changes["title"] or "").strip()
        if not 1 <= len(t) <= 100:
            raise PMError("VALIDATION", "A title is 1 to 100 characters.", details={"field": "title"})
        norm["title"] = t
    if "status" in changes:
        if changes["status"] not in PROJECT_STATUSES:
            raise PMError("VALIDATION", "Status is one of " + ", ".join(PROJECT_STATUSES) + ".", details={"field": "status"})
        if p.get("system") and changes["status"] != "active":
            raise PMError("VALIDATION", "A system project stays active; hide it instead.", details={"field": "status"})
        norm["status"] = changes["status"]
    if "autonomy" in changes:
        if changes["autonomy"] not in AUTONOMY:
            raise PMError("VALIDATION", "Autonomy is one of " + ", ".join(AUTONOMY) + ".", details={"field": "autonomy"})
        norm["autonomy"] = changes["autonomy"]
    if "body" in changes:
        norm["body"] = str(changes["body"] or "")
    if "group" in changes:
        norm["group"] = clean_group(changes["group"])
    if "hidden" in changes:
        if not isinstance(changes["hidden"], bool):
            raise PMError("VALIDATION", "hidden is true or false.", details={"field": "hidden"})
        norm["hidden"] = changes["hidden"]

    plan: dict = {"slug": p["id"]}
    retype = "module" in changes or "project_type" in changes
    new_module = (changes.get("module") or None) if "module" in changes else p.get("module")
    if retype:
        wanted = changes.get("project_type")
        if "project_type" not in changes and "module" in changes:
            same = st.registry.find_type(new_module, p.get("project_type"))
            wanted = same["id"] if same else None  # keep the type name when the new module has it
        pt = resolve_type(st, new_module, wanted)
        old_ids = [s["id"] for s in st.registry.stages(p)]
        new_ids = [s["id"] for s in pt.get("stages", [])]
        cur = p.get("stage")
        target = changes.get("stage") if "stage" in changes else (cur if cur in new_ids else (new_ids[0] if new_ids else None))
        norm.update(module=pt["module"], project_type=pt["id"], stage=target)
        orphans = [g for g in st.gates(p["id"], "pending") if g.get("stage") and g["stage"] not in new_ids]
        unknown_kinds = sorted({i["kind"] for i in st.query("item", project=p["id"])
                                if ":" in i.get("kind", "") and i["kind"] not in pt.get("item_kinds", [])})
        plan["stage"] = {"current": cur, "current_known": cur in old_ids, "new": target, "kept": target == cur,
                         "new_stages": [{"id": s["id"], "title": s["title"]} for s in pt.get("stages", [])],
                         "type_title": pt["title"]}
        plan["orphan_gates"] = [{"id": g["id"], "stage": g["stage"], "title": g["title"]} for g in orphans]
        plan["unknown_item_kinds"] = unknown_kinds
    elif "stage" in changes:
        ids = [s["id"] for s in st.registry.stages(p)]
        if changes["stage"] not in ids:
            raise PMError("VALIDATION", "Stage is one of " + ", ".join(ids) + ".", details={"field": "stage"})
        norm["stage"] = changes["stage"]
    if "method" in changes or retype:
        mod = norm.get("module", p.get("module"))
        offered = {m["id"] for m in st.registry.methods(mod)}
        m = (str(changes["method"]).strip() or None) if changes.get("method") is not None else None
        if "method" not in changes:  # retyping: keep the current method only if the module offers it
            m = p.get("method") if p.get("method") in offered else None
        if m and m not in offered:
            raise PMError("VALIDATION", f"Method {m} is not offered by this module.", details={"field": "method"})
        norm["method"] = m
    defaults = {"hidden": False, "group": None, "method": None}
    plan["changes"] = norm
    plan["changed"] = [k for k, v in norm.items() if p.get(k, defaults.get(k)) != v]
    return plan


def check_project_set_gate(p: dict, changes: dict, actor: Actor) -> None:
    """Apply the actor rules for editing: humans may change anything; agents only hidden, group, body, method,
    and a few status moves (lifecycle sections 2 and 3)."""
    if actor.is_human:
        return
    for k, v in changes.items():
        if k in AGENT_PROJECT_FIELDS:
            if k == "hidden":
                _agent_ok(p, actor, "Hiding a project")
            continue
        if k == "status" and v in ("paused", "active", "archived") and not (v == "active" and p.get("status") == "done"):
            if v != "paused":
                _agent_ok(p, actor, "Archiving or restoring a project")
            continue
        actor.require_human(f"Changing {k} on a project", "A human can change it on the project's Edit page, or: pm project set <slug> " + k + "=... --as-human")


# ---------- hide, archive ----------
def hide(st: Store, slug: str, actor: Actor, undo: bool = False) -> dict:
    """Set or clear the declutter flag. Cosmetic: data, items and gates stay where they are."""
    with st.lock():
        p = st.project(slug)
        _agent_ok(p, actor, "Showing or hiding a project")
        if bool(p.get("hidden")) == (not undo):
            raise PMError("CONFLICT", f"Project {slug} is already {'visible' if undo else 'hidden'}.")
        p["hidden"] = not undo
        local_field(p, "hidden")
        return st.save(p, actor, "project.unhide" if undo else "project.hide")


def unhide(st: Store, slug: str, actor: Actor) -> dict:
    """Inverse of hide."""
    return hide(st, slug, actor, undo=True)


def waiting_for(st: Store, slug: str) -> dict:
    """What waits for a human in a project: pending gates and open items needing a look."""
    gates = st.gates(slug, "pending")
    items = [i for i in st.query("item", project=slug)
             if i["status"] not in ("done", "dropped") and (i["status"] in ("review", "needs-input") or i.get("human-required"))]
    return {"gates": gates, "items": items}


def archive_preview(st: Store, slug: str) -> dict:
    """Preview of archiving: pending gates (they stay pending) and the open items."""
    p = st.project(slug)
    items = st.query("item", project=slug)
    return {"slug": slug, "title": p["title"], "pending_gates": st.gates(slug, "pending"),
            "open_items": sum(1 for i in items if i["status"] not in ("done", "dropped")),
            "note": "Archiving rejects nothing. Pending gates stay pending and are listed on the Bridge."}


def archive(st: Store, slug: str, actor: Actor, dry_run: bool = False) -> dict:
    """Archive a project (status archived), remembering its previous status for restore."""
    with st.lock():
        p = st.project(slug)
        if p.get("system"):
            raise PMError("VALIDATION", "A system project cannot be archived. Hide it instead.")
        if p["status"] == "archived":
            raise PMError("CONFLICT", f"Project {slug} is already archived.")
        _agent_ok(p, actor, "Archiving a project")
        if dry_run:
            return archive_preview(st, slug)
        p["x-pm"] = {**(p.get("x-pm") or {}), "status_before_archive": p["status"]}
        p["status"] = "archived"
        local_field(p, "status")
        return st.save(p, actor, "project.archive", {"pending_gates": len(st.gates(slug, "pending"))})


def restore(st: Store, slug: str, actor: Actor) -> dict:
    """Return an archived project to the status it had before."""
    with st.lock():
        p = st.project(slug)
        if p["status"] != "archived":
            raise PMError("CONFLICT", f"Project {slug} is not archived.", "To bring one back from the trash: pm trash restore <slug>")
        _agent_ok(p, actor, "Restoring a project")
        xpm = dict(p.get("x-pm") or {})
        p["status"] = xpm.pop("status_before_archive", None) or "active"
        p["x-pm"] = xpm
        local_field(p, "status")
        return st.save(p, actor, "project.restore")


# ---------- facts for confirmation pages and Cleanup ----------
def count_log_lines(body: str | None) -> int:
    """Count '- ' lines under a '## Log' heading in a body."""
    text = body or ""
    if "## Log" not in text:
        return 0
    return sum(1 for ln in text.split("## Log", 1)[1].splitlines() if ln.startswith("- "))


def project_facts(st: Store, p: dict) -> dict:
    """The numbers a confirmation page shows, and the Cleanup table's columns and flags."""
    recs = st.records_in_project(p["id"])
    items = [r for r in recs if r["type"] == "item"]
    mirrored = [i for i in items if is_mirrored(i)]
    sample_items = [i for i in items if i.get("source") == "sample"]
    gates = [r for r in recs if r["type"] == "gate"]
    pending = [g for g in gates if g["status"] == "pending"]
    open_items = [i for i in items if i["status"] not in ("done", "dropped")]
    origin = dict(p.get("origin") or {})
    if not origin.get("kind"):
        origin = {"kind": "import", "ref": (mirrored[0]["source"] if mirrored else "brain")} if (mirrored or (p.get("external_ids") or {})) else {"kind": "manual"}
    if sample_items and len(sample_items) == len(items):
        origin = {"kind": "sample"}
    stamps = [r.get("updated") or "" for r in recs] + [p.get("updated") or ""]
    flags = []
    if len(items) == 1:
        flags.append("Single ticket")
    if not open_items:
        flags.append("No open items")
    if origin["kind"] == "sample":
        flags.append("Sample")
    if pending:
        flags.append("Pending gate")
    return {"slug": p["id"], "title": p["title"], "group": p.get("group"), "origin": origin, "items": len(items),
            "mirrored_items": len(mirrored), "mirrored_sources": sorted({i["source"] for i in mirrored}),
            "pm_owned_items": sum(1 for i in items if i.get("source", "pm") == "pm"), "open_items": len(open_items),
            "gates": len(gates), "pending_gates": len(pending), "pending_gate_list": pending,
            "questions": sum(1 for r in recs if r["type"] == "question"),
            "log_lines": sum(count_log_lines(i.get("body")) for i in items) + count_log_lines(p.get("body")),
            "last_activity": max(stamps) if stamps else "", "flags": flags,
            "state": "hidden" if p.get("hidden") else p.get("status")}


# ---------- trash ----------
def trash_dir(st: Store) -> Path:
    """Where trashed project folders and merge manifests live (outside the indexed workspace)."""
    return st.root / "trash"


def trash_entries(st: Store) -> list[dict]:
    """Every trashed project folder with its metadata, newest first (reads each folder's .trash.yaml)."""
    out = []
    base = trash_dir(st) / "projects"
    for d in sorted(base.iterdir()) if base.is_dir() else []:
        meta_file = d / ".trash.yaml"
        if d.is_dir() and meta_file.is_file():
            try:
                meta = yaml.safe_load(meta_file.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError:
                continue
            out.append({**meta, "id": d.name, "path": str(d)})
    return sorted(out, key=lambda e: e.get("trashed_at", ""), reverse=True)


def trashed_slugs(st: Store) -> set[str]:
    """Slugs held by trash entries; they stay reserved until the entry is purged."""
    return {e.get("slug") for e in trash_entries(st)}


def find_entry(st: Store, key: str) -> dict:
    """Find a trash entry by its id, or by slug (the newest entry for that slug)."""
    entries = trash_entries(st)
    hit = next((e for e in entries if e["id"] == key), None) or next((e for e in entries if e.get("slug") == key), None)
    if not hit:
        raise PMError("NOT_FOUND", f"Nothing in the trash matches {key}.", "List the trash with: pm trash list")
    return hit


def _dir_size(path: Path) -> tuple[int, list[tuple[str, int]]]:
    files = [(str(f.relative_to(path)), f.stat().st_size) for f in sorted(path.rglob("*")) if f.is_file()]
    return sum(n for _, n in files), files


def trash_preview(st: Store, slug: str) -> dict:
    """What trashing would change, with the counts of lifecycle section 3, without changing anything."""
    p = st.project(slug)
    f = project_facts(st, p)
    return {**f, "needs_typed_slug": f["pm_owned_items"] > 0, "tombstone": {"slug": slug, "reason": "trashed"},
            "note": SOURCE_NOTE + " They will not be imported again unless the rule is removed."}


def _move_to_trash(st: Store, p: dict, actor: Actor, reason: str, merged_into: str | None = None,
                   merge_id: str | None = None, tombstone: bool = True) -> dict:
    """Move a project folder to trash/projects/<slug>--<time>, drop it from the index, write its tombstone and an
    event. os.rename is atomic within one filesystem, so the folder is either fully moved or not at all."""
    slug = p["id"]
    src = st.ws / "projects" / slug
    if not src.is_dir():
        raise PMError("NOT_FOUND", f"Project {slug} has no folder to move.")
    facts = project_facts(st, p)
    tid = f"{slug}--{_stamp()}"
    while (trash_dir(st) / "projects" / tid).exists():
        tid += "x"
    dest = trash_dir(st) / "projects" / tid
    dest.parent.mkdir(parents=True, exist_ok=True)
    rules.load(st)  # fail before moving anything if the rules file cannot be updated
    os.rename(src, dest)
    size, _ = _dir_size(dest)
    meta = {"slug": slug, "title": p["title"], "trashed_at": now(), "by": actor.name, "by_class": actor.cls, "via": actor.via,
            "reason": reason, "items": facts["items"], "size_bytes": size, "restore_status": p.get("status"),
            "origin": ({"kind": "merge", "ref": merged_into} if reason == "merge" else facts["origin"])}
    if reason == "merge":
        meta.update(merged_into=merged_into, merge_id=merge_id)
    (dest / ".trash.yaml").write_text(yaml.safe_dump(meta, sort_keys=False), encoding="utf-8")
    st.drop_tree(src)
    if tombstone:  # removing sample data writes no tombstone, so it can be loaded again
        rules.add_tombstone(st, slug, "merged" if reason == "merge" else "trashed", merged_into=merged_into)
    return {**meta, "id": tid, "path": str(dest)}


def trash_project(st: Store, slug: str, actor: Actor, confirm: str | None = None, dry_run: bool = False) -> dict:
    """Trash a project. Human only. A project holding items that exist only in this app needs its slug typed."""
    with st.lock():
        preview = trash_preview(st, slug)
        p = st.project(slug)
        if p.get("system"):
            raise PMError("VALIDATION", "A system project cannot be trashed. Hide it instead.")
        if dry_run:
            return preview
        actor.require_human("Trashing a project", "Preview it with --dry-run; a human trashes it in the web UI or with --as-human.")
        if preview["needs_typed_slug"] and (confirm or "").strip() != slug:
            raise PMError("VALIDATION", f"Type the slug {slug} to confirm. This project holds {preview['pm_owned_items']} "
                          "item(s) that exist only in this app.", "CLI: --confirm <slug>", details={"field": "confirm"})
        entry = _move_to_trash(st, p, actor, "trash")
        st.event(actor, "project.trash", p["ref"], {"entry": entry["id"], "items": preview["items"]})
        return {**entry, "slug": slug}


def restore_conflicts(st: Store, entry: dict) -> list[str]:
    """Reasons a trash entry cannot return: the slug is in use, or it was merged away."""
    out = []
    if entry.get("reason") == "merge":
        out.append(f"Merged into {entry.get('merged_into')}. Undo the merge to bring it back.")
    if any(p["id"] == entry["slug"] for p in st.query("project")) or (st.ws / "projects" / entry["slug"]).exists():
        out.append(f"The slug {entry['slug']} is now used by another project.")
    return out


def _restore_entry(st: Store, entry: dict, actor: Actor, action: str) -> dict:
    """Move a trash entry back into the workspace, index it, and remove its tombstone."""
    dest = st.ws / "projects" / entry["slug"]
    os.rename(entry["path"], dest)
    (dest / ".trash.yaml").unlink(missing_ok=True)
    st.index_tree(dest)
    rules.remove_tombstone(st, entry["slug"])
    p = st.project(entry["slug"])
    st.event(actor, action, p["ref"], {"entry": entry["id"]})
    return p


def trash_restore(st: Store, key: str, actor: Actor, dry_run: bool = False) -> dict:
    """Bring a trashed project back with its items. Human only; conflicts are reported, never overwritten."""
    with st.lock():
        entry = find_entry(st, key)
        conflicts = restore_conflicts(st, entry)
        if dry_run:
            return {"entry": entry, "conflicts": conflicts}
        actor.require_human("Restoring from the trash", "A human restores it on the Trash page or with: pm trash restore <slug> --as-human --yes")
        if conflicts:
            raise PMError("CONFLICT", conflicts[0], "Resolve the conflict first.", details=conflicts)
        return _restore_entry(st, entry, actor, "project.untrash")


def trash_purge(st: Store, key: str, actor: Actor, confirm: str | None = None, dry_run: bool = False) -> dict:
    """Permanently delete one trash entry. CLI only (no HTTP route): human, with the slug typed. The path is
    resolved and must sit inside trash/projects, so nothing outside the data directory can be touched."""
    with st.lock():
        entry = find_entry(st, key)
        path = Path(entry["path"])
        root = (trash_dir(st) / "projects").resolve()
        resolved = path.resolve()
        if path.is_symlink() or root not in resolved.parents:
            raise PMError("VALIDATION", "That path is outside the trash and will not be deleted.")
        size, files = _dir_size(resolved)
        preview = {"entry": entry["id"], "slug": entry["slug"], "files": [{"path": f, "bytes": n} for f, n in files], "bytes": size}
        if dry_run:
            return preview
        actor.require_human("Purging the trash", "Use: pm trash purge <id> --as-human --yes --confirm <slug>")
        if (confirm or "").strip() != entry["slug"]:
            raise PMError("VALIDATION", f"Type the slug {entry['slug']} with --confirm to purge it for good.")
        shutil.rmtree(resolved)
        st.event(actor, "trash.purge", f"pm:project/{entry['slug']}", {"entry": entry["id"], "removed": [f["path"] for f in preview["files"]]})
        return preview


# ---------- merge ----------
def _merge_dir(st: Store) -> Path:
    return trash_dir(st) / "merges"


def stable_hash(rec: dict) -> str:
    """Hash of a record as it would be read back from its file (dump then parse), so a record held in memory and the
    same record re-read from disk compare equal."""
    return records.content_hash(records.parse(records.dump(rec)))


def _alias_plan(st: Store, p: dict, recs: list[dict]) -> dict:
    """Which import-rule aliases a merge writes: the source namespaces of mirrored items and the raw-name keys."""
    sources = sorted({r["source"] for r in recs if is_mirrored(r)}) or ["brain"]
    keys = [p["id"], p.get("title") or ""] + [(r.get("x-brain") or {}).get("project_raw") or "" for r in recs]
    keys = [k for k in dict.fromkeys(rules.normalise_raw(k) for k in keys) if k]
    return {"sources": sources, "keys": keys}


def merge_preview(st: Store, frm: str, into: str) -> dict:
    """What merging would move and clear, and which rule it would write (lifecycle section 3)."""
    p = st.project(frm)
    if p.get("system"):
        raise PMError("VALIDATION", "A system project cannot be merged away.")
    if frm == into:
        raise PMError("VALIDATION", "Choose a different project to merge into.", details={"field": "into"})
    creating = into == "unsorted" and not st.get("pm:project/unsorted")
    dest = None if creating else st.project(into)
    recs = st.records_in_project(frm)
    dest_ids = [s["id"] for s in (st.registry.stages(dest) if dest else GENERIC_TYPE["stages"])]
    counts: dict = {}
    for r in recs:
        counts[r["type"]] = counts.get(r["type"], 0) + 1
    cleared = [{"ref": r["ref"], "stage": r["stage"]} for r in recs if r["type"] == "item" and r.get("stage") and r["stage"] not in dest_ids]
    warnings = []
    if dest and (p.get("module"), p.get("project_type")) != (dest.get("module"), dest.get("project_type")):
        warnings.append("The target project has a different type, so its phases differ. Item stages it does not have are cleared.")
    alias = _alias_plan(st, p, recs)
    return {"from": frm, "into": into, "from_title": p["title"], "into_title": dest["title"] if dest else "Unsorted",
            "creates_target": creating, "counts": counts, "total": len(recs), "stage_cleared": cleared, "warnings": warnings,
            "pinned": sum(1 for r in recs if is_mirrored(r)), "alias": {**alias, "slug": into},
            "note": SOURCE_NOTE, "needs_typed_slug": False}


def merge(st: Store, frm: str, into: str, actor: Actor, dry_run: bool = False) -> dict:
    """Merge one project into another in a single lock: move every record, pin mirrored items, write the alias rule
    and a tombstone, trash the emptied project and save a manifest that lets `merge_undo` reverse it."""
    with st.lock():
        preview = merge_preview(st, frm, into)
        if dry_run:
            return preview
        actor.require_human("Merging projects", "Preview with --dry-run; a human merges in the web UI or with --as-human --yes.")
        rules.load(st)
        if preview["creates_target"]:
            ensure_unsorted(st, actor)
        p = st.project(frm)
        dest = st.project(into)
        dest_ids = {s["id"] for s in st.registry.stages(dest)}
        merge_id = f"mrg-{_stamp()}-{uuid.uuid4().hex[:4]}"
        moved = []
        for rec in st.records_in_project(frm):
            before = {"ref": rec["ref"], "type": rec["type"], "project": frm, "stage": rec.get("stage"),
                      "had_pin": bool((rec.get("x-pm") or {}).get("project_pinned")),
                      "had_local": "project" in ((rec.get("x-pm") or {}).get("local_fields") or [])}
            rec["project"] = into
            if rec["type"] == "item" and rec.get("stage") and rec["stage"] not in dest_ids:
                rec.pop("stage")
            if is_mirrored(rec):
                rec["x-pm"] = {**(rec.get("x-pm") or {}), "project_pinned": True}
                local_field(rec, "project")
            saved = st.save(rec, actor, f"{rec['type']}.move", {"from": frm, "to": into, "merge": merge_id})
            moved.append({**before, "hash_after": stable_hash(saved)})
        alias = preview["alias"]
        added = {src: rules.add_aliases(st, src, alias["keys"], into) for src in alias["sources"]}
        entry = _move_to_trash(st, p, actor, "merge", merged_into=into, merge_id=merge_id)
        manifest = {"merge_id": merge_id, "from": frm, "into": into, "at": now(), "by": actor.name, "trash_entry": entry["id"],
                    "moved": moved, "alias_added": added, "undone_at": None}
        _merge_dir(st).mkdir(parents=True, exist_ok=True)
        records.atomic_write(_merge_dir(st) / f"{merge_id}.yaml", yaml.safe_dump(manifest, sort_keys=False))
        st.event(actor, "project.merge", p["ref"], {"merge": merge_id, "into": into, "moved": len(moved)})
        return {"merge_id": merge_id, "from": frm, "into": into, "moved": len(moved), "preview": preview}


def load_manifest(st: Store, merge_id: str) -> dict:
    """Read a merge manifest by id; the id is checked against a pattern so it cannot name another path."""
    if not re.fullmatch(r"mrg-[0-9TZ]+-[0-9a-f]{4}", merge_id or ""):
        raise PMError("NOT_FOUND", f"No merge {merge_id}.", "Merges are listed on the Trash page.")
    f = _merge_dir(st) / f"{merge_id}.yaml"
    if not f.is_file():
        raise PMError("NOT_FOUND", f"No merge {merge_id}.")
    return yaml.safe_load(f.read_text(encoding="utf-8"))


def merge_undo(st: Store, merge_id: str, actor: Actor, force: bool = False, dry_run: bool = False) -> dict:
    """Reverse a merge. Refuses when a moved record changed since (its hash differs), unless force; with force the
    unchanged records go back and the changed ones stay where they are, and are reported."""
    with st.lock():
        m = load_manifest(st, merge_id)
        if m.get("undone_at"):
            raise PMError("CONFLICT", f"Merge {merge_id} was already undone.")
        entry = next((e for e in trash_entries(st) if e["id"] == m["trash_entry"]), None)
        if not entry:
            raise PMError("CONFLICT", "The merged project is no longer in the trash (it was purged), so the merge cannot be undone.")
        conflicts = restore_conflicts(st, {**entry, "reason": "trash"})
        if conflicts:
            raise PMError("CONFLICT", conflicts[0], details=conflicts)
        changed, missing, ok = [], [], []
        for mv in m["moved"]:
            cur = st.get(mv["ref"])
            if cur is None:
                missing.append(mv["ref"])
            elif stable_hash(cur) != mv["hash_after"]:
                changed.append(mv["ref"])
            else:
                ok.append(mv)
        report = {"merge_id": merge_id, "from": m["from"], "into": m["into"], "restorable": [x["ref"] for x in ok],
                  "changed": changed, "missing": missing}
        if dry_run:
            return report
        actor.require_human("Undoing a merge", "A human undoes it on the Trash page or with: pm project merge --undo <id> --as-human --yes")
        if (changed or missing) and not force:
            raise PMError("CONFLICT", f"{len(changed) + len(missing)} moved record(s) changed since the merge, so nothing was undone.",
                          "Review them, or use --force to restore only the unchanged ones.", details=report)
        project = _restore_entry(st, entry, actor, "project.untrash")
        for mv in ok:
            rec = st.get(mv["ref"])
            rec["project"] = m["from"]
            if mv.get("stage") is not None:
                rec["stage"] = mv["stage"]
            xpm = dict(rec.get("x-pm") or {})
            if not mv.get("had_pin"):
                xpm.pop("project_pinned", None)
            if not mv.get("had_local"):
                left = [f for f in (xpm.get("local_fields") or []) if f != "project"]
                xpm["local_fields"] = left
                if not left:
                    xpm.pop("local_fields")
            if xpm:
                rec["x-pm"] = xpm
            else:
                rec.pop("x-pm", None)
            st.save(rec, actor, f"{rec['type']}.move", {"from": m["into"], "to": m["from"], "undo": merge_id})
        for src, keys in (m.get("alias_added") or {}).items():
            rules.remove_aliases(st, src, keys, m["into"])
        m["undone_at"] = now()
        records.atomic_write(_merge_dir(st) / f"{merge_id}.yaml", yaml.safe_dump(m, sort_keys=False))
        st.event(actor, "project.unmerge", project["ref"], {"merge": merge_id, "restored": len(ok), "left": changed + missing})
        return {**report, "project": project["id"]}


# ---------- unsorted ----------
def ensure_unsorted(st: Store, actor: Actor) -> dict:
    """Create the system project `unsorted` the first time something needs it. Never created empty by itself."""
    with st.lock():
        existing = st.get("pm:project/unsorted")
        if existing:
            return existing
        return st.project_new("unsorted", "Unsorted", actor, system=True,
                              body="Tickets that have no project yet. Move each one to a project.\n")


def unsorted_items(st: Store) -> list[dict]:
    """Open items held by the unsorted project (empty when the project does not exist)."""
    return [i for i in st.query("item", project="unsorted") if i["status"] not in ("done", "dropped")]


def move_item(st: Store, ref: str, target: str, actor: Actor, remember: bool = False) -> dict:
    """Move one item to a project (item.move event). With remember, write an alias rule from the item's raw
    project string (x-brain.project_raw) to the target, so the next import places it there (screens S7)."""
    with st.lock():
        item = st.find_item(ref)
        moved = st.item_set(ref, {"project": target}, actor)
        raw = (item.get("x-brain") or {}).get("project_raw")
        if remember and raw and is_mirrored(item):
            rules.add_aliases(st, item["source"], [raw], target)
        return moved


# ---------- bulk ----------
def bulk(st: Store, action: str, slugs: list[str], actor: Actor, into: str | None = None, confirms: dict | None = None) -> dict:
    """Run one operation per project (one event each) and report done and skipped with reasons; never silent."""
    ops = {
        "hide": lambda s: hide(st, s, actor),
        "unhide": lambda s: unhide(st, s, actor),
        "archive": lambda s: archive(st, s, actor),
        "restore": lambda s: restore(st, s, actor),
        "trash": lambda s: trash_project(st, s, actor, (confirms or {}).get(s)),
        "merge": lambda s: merge(st, s, into or "", actor),
    }
    if action not in ops:
        raise PMError("USAGE", f"Unknown bulk action {action}.", "Use one of: " + ", ".join(ops))
    done, skipped = [], []
    for s in dict.fromkeys(slugs):
        try:
            ops[action](s)
            done.append(s)
        except PMError as e:
            skipped.append({"slug": s, "reason": e.message})
    return {"action": action, "done": done, "skipped": skipped}


# ---------- lists and counts ----------
def project_rows(st: Store, show: str = "active", q: str = "", sort: str = "title", include_system: bool = False) -> list[dict]:
    """Project summaries filtered by state, searched by title or slug, and sorted (screens S2a). Filters follow the
    state table of lifecycle section 2."""
    if show not in SHOW_FILTERS:
        raise PMError("USAGE", f"Unknown filter {show}.", "Use one of: " + ", ".join(SHOW_FILTERS))
    quiet_waiting = {r["slug"] for r in waiting_in_quiet_projects(st)["projects"]} if show == "waiting" else set()
    keep = {
        "active": lambda p: p["status"] in ("active", "paused") and not p.get("hidden"),
        "all": lambda p: True,
        "paused": lambda p: p["status"] == "paused" and not p.get("hidden"),
        "finished": lambda p: p["status"] == "done" and not p.get("hidden"),
        "archived": lambda p: p["status"] == "archived",
        "hidden": lambda p: bool(p.get("hidden")),
        "waiting": lambda p: p["id"] in quiet_waiting,
    }[show]
    needle = q.strip().lower()
    rows = []
    for p in st.query("project"):
        if (p.get("system") and not include_system) or not keep(p):
            continue
        if needle and needle not in p["id"].lower() and needle not in p["title"].lower():
            continue
        s = st.project_summary(p)
        stages = {x["id"]: x for x in st.registry.stages(p)}
        s["stage_title"] = stages.get(p.get("stage"), {}).get("title", p.get("stage") or "none")
        s["module_title"] = st.registry.modules.get(p.get("module") or "", {}).get("title")
        s["open_items"] = s["total"] - s["counts"].get("done", 0) - s["counts"].get("dropped", 0)
        s["last_activity"] = max([r.get("updated") or "" for r in st.records_in_project(p["id"])] + [p.get("updated") or ""])
        s["counted"] = is_counted(p)
        rows.append(s)
    keyfn = {"title": lambda r: r["title"].lower(), "last": lambda r: r["last_activity"], "open": lambda r: r["open_items"],
             "group": lambda r: ((r.get("group") or "~").lower(), r["title"].lower())}.get(sort, lambda r: r["title"].lower())
    return sorted(rows, key=keyfn, reverse=sort in ("last", "open"))


def waiting_in_quiet_projects(st: Store) -> dict:
    """Pending gates and human-attention items in hidden or archived projects: the quiet line on the Bridge. A gate
    is never invisible without a trace (lifecycle section 2)."""
    projects = []
    for p in st.query("project"):
        if p.get("system") or not (p.get("hidden") or p["status"] == "archived"):
            continue
        w = waiting_for(st, p["id"])
        n = len(w["gates"]) + len(w["items"])
        if n:
            projects.append({"slug": p["id"], "title": p["title"], "gates": len(w["gates"]), "items": len(w["items"]), "count": n})
    return {"count": sum(x["count"] for x in projects), "projects": projects}
