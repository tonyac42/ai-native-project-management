"""Import orchestration: decide each ticket's project from the rules, build a plan, stage it for review, apply it.

The pieces, in the order a ticket meets them: an adapter reads files (`adapters.ticket_folder.scan`), `resolve` turns raw
project strings into projects using `rules.classify`, `interchange.plan` compares the result with the store, `stage`
saves the plan under workspace/inbox/plans/ so a person can review it, and `apply_plan` applies it as a human.
A source folder is only ever read here. Plans are plain JSON files, so they survive a restart.
"""

import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import FORMAT_VERSION, interchange, records, rules
from .adapters import ticket_folder
from .errors import Actor, PMError
from .store import now

PLAN_DAYS = 7
_PLAN_ID = re.compile(r"^plan-\d{8}T\d{6}Z-[0-9a-f]{4}$")
UNSORTED_BODY = "Tickets that have no project yet. Move each one to a project.\n"


# ---------- deciding projects ----------
def _project_record(slug: str, title: str, source: str, count: int, o: dict) -> dict:
    """A project record for a project an import would create. Create-once: later imports touch only x-<source> and external_ids."""
    return {"pm_format": FORMAT_VERSION, "type": "project", "id": slug, "source": "pm", "ref": f"pm:project/{slug}",
            "slug": slug, "title": o.get("title") or slug, "status": "active", "autonomy": "propose",
            "module": o.get("module"), "project_type": o.get("project_type") or "generic", "hidden": False,
            "group": o.get("group"), "system": False, "origin": {"kind": "import", "ref": source},
            "created": "1970-01-01", "updated": "1970-01-01", "external_ids": {source: slug},
            f"x-{source}": {"ticket_count": count},
            "body": f"Populated from {source} ({count} ticket{'s' if count != 1 else ''}). "
                    "Statuses and priorities belong to the source; local readiness and gates are decided here.\n"}


def resolve(source: str, tickets: list[dict], cfg: dict, exists: set[str], tombs: dict[str, dict], *, interactive: bool,
            allow_new: bool, choices: dict) -> dict:
    """Group tickets by normalised raw project string, classify each group and assign every ticket a project.

    Unattended (a script): never creates a project from a messy name; creates plain-name projects only when allow_new.
    Interactive (a person at the review page): messy names and collisions need a choice before apply. Returns rows
    for the Projects-found table, the project and item records, warnings, blocking problems and tombstoned groups."""
    groups: dict[str, list[dict]] = {}
    for t in tickets:
        groups.setdefault(rules.normalise_raw((t.get(f"x-{source}") or {}).get("project_raw", "")), []).append(t)
    rows = []
    for key, ts in groups.items():
        row = rules.classify((ts[0].get(f"x-{source}") or {}).get("project_raw", ""), cfg, exists, tombs, choices.get(key))
        rows.append({**row, "tickets": len(ts), "choice": choices.get(key), "needs_choice": False, "collision": [], "final": None})
    warnings: list[str] = []
    blocking: list[str] = []
    # Collision: two different raw strings that would both default to the same slug (no rule or choice says which is meant).
    by_slug: dict[str, list[dict]] = {}
    for r in rows:
        if r["status"] in ("existing", "new", "messy") and r["rule"] is None:
            by_slug.setdefault(rules.plain_slug(r["key"]), []).append(r)
    for slug, rs in by_slug.items():
        if len(rs) > 1:
            names = " and ".join(repr(r["raw"]) for r in rs)
            warnings.append(f"{names} both map to {slug}; choose which project each one means")
            blocking.append(f"collision on {slug}: {names}")
            for r in rs:
                r["needs_choice"] = True
                r["collision"] = [o["raw"] for o in rs if o is not r]
    to_create: dict[str, dict] = {}
    for r in rows:
        st_, n = r["status"], r["tickets"]
        if st_ in ("ignored", "tombstoned"):
            continue
        if st_ == "placeholder":
            r["final"] = "unsorted"
        elif st_ in ("alias", "existing"):
            r["final"] = r["slug"]
        elif st_ == "new":
            if interactive or allow_new:
                r["final"] = r["slug"]
            else:
                r["final"] = "unsorted"
                warnings.append(f"{r['raw']!r}: no project {r['slug']} yet; {n} ticket(s) put in Unsorted. Pass --allow-new-projects to create it.")
        else:  # messy
            r["final"] = "unsorted"
            if interactive:
                r["needs_choice"] = True
                blocking.append(f"{r['raw']!r} needs a decision")
            else:
                warnings.append(f"{r['raw']!r}: not a plain project name; {n} ticket(s) put in Unsorted")
        fin = r["final"]
        if fin not in exists and fin != "unsorted" and fin not in to_create:
            ch = r["choice"] or {}
            o = {**(cfg["projects"].get(fin) or {}), **{k: v for k, v in ch.items() if k in ("title", "group", "module", "project_type") and v}}
            o.setdefault("title", r["raw"] if r["status"] == "new" else fin)
            to_create[fin] = o
    final_of = {r["key"]: r["final"] for r in rows}
    items, counts = [], {}
    for t in tickets:
        fin = final_of.get(rules.normalise_raw((t.get(f"x-{source}") or {}).get("project_raw", "")))
        if not fin:
            continue
        items.append({**t, "project": fin})
        counts[fin] = counts.get(fin, 0) + 1
    projects = [{**_project_record(slug, o["title"], source, counts.get(slug, 0), o), "_lazy": True} for slug, o in sorted(to_create.items())]
    for slug in sorted(s for s in counts if s in exists and s != "unsorted"):
        # An existing project is listed so its x-<source> data can refresh; the importer changes nothing else.
        projects.append(_project_record(slug, slug, source, counts[slug], {}))
    if counts.get("unsorted") and "unsorted" not in exists:
        base = _project_record("unsorted", "Unsorted", source, 0, {})
        projects.append({**{k: v for k, v in base.items() if k != f"x-{source}"}, "system": True, "origin": {"kind": "manual"},
                         "external_ids": {}, "body": UNSORTED_BODY, "_lazy": True})
    tombstoned = [{"slug": r["slug"], "raw": r["raw"], "tickets": r["tickets"], "reason": r["reason"]} for r in rows if r["status"] == "tombstoned"]
    for r in rows:
        r["exists"] = bool(r["final"]) and r["final"] in exists
    return {"rows": rows, "projects": projects, "items": items, "warnings": warnings, "blocking": blocking, "tombstoned": tombstoned}


# ---------- plans ----------
def legacy_projects(st, cfg: dict) -> list[dict]:
    """Existing projects whose name is a placeholder (for example one called unknown, made by an older import). They are
    never moved automatically; this lists them with the commands a person can use (lifecycle section 4)."""
    low = {rules.normalise_raw(p).casefold() for p in cfg["placeholders"] if p}
    out = []
    for p in st.query("project"):
        if not p.get("system") and p["id"].casefold() in low:
            n = len(st.query("item", project=p["id"]))
            out.append({"slug": p["id"], "items": n,
                        "suggest": f"pm project merge {p['id']} unsorted --as-human --yes   (or move each ticket: pm item set <ref> project=<slug> --as-human --yes)"})
    return out


def _finish(st, pl: dict, doc: dict, err: str | None, cfg: dict) -> dict:
    """Attach the rules state and the legacy-project notice to a plan."""
    pl["rules_error"] = err
    pl["dry_run_only"] = bool(err)
    if err:
        pl["blocking"] = pl.get("blocking", []) + ["the import rules file is invalid, so imports are dry-run only"]
    pl["legacy_projects"] = legacy_projects(st, cfg)
    return pl


def build_ticket_plan(st, root, *, interactive: bool = False, allow_new: bool = False, choices: dict | None = None,
                      project_map: dict | None = None, mode: str = "upsert", scanned: dict | None = None) -> dict:
    """Dry-run a ticket folder against the store and the rules. `scanned` lets a staged plan re-plan without the folder."""
    doc, err = rules.load_safe(st)
    doc = rules.overlay_map(doc, ticket_folder.NAMESPACE, project_map)
    cfg = rules.source_config(doc, ticket_folder.NAMESPACE)
    scanned = scanned or ticket_folder.scan(root, cfg["skip_files"])
    exists = {p["id"] for p in st.query("project")}
    header, recs = ticket_folder.read(scanned["source"]["folder"], rules_doc=doc, exists=exists,
                                      tombstones={t["slug"]: t for t in doc["tombstones"]}, interactive=interactive,
                                      allow_new=allow_new, choices=choices or {}, scanned=scanned)
    pl = interchange.plan(st, recs, header, mode)
    pl["payload"] = {"kind": "ticket-folder", "scan": scanned, "interactive": interactive, "allow_new": allow_new, "mode": mode}
    pl["header"] = {k: v for k, v in header.items() if k != "x-import"}
    return _finish(st, pl, doc, err, cfg)


def _dirty(project, cfg: dict) -> bool:
    """A bundle item's project is a raw name, not a slug, when it is not slug-shaped or is a placeholder."""
    p = str(project or "")
    return not rules.SLUG.fullmatch(p) or p.casefold() in {x.casefold() for x in cfg["placeholders"]}


def build_bundle_plan(st, header: dict, recs: list[dict], *, interactive: bool = False, allow_new: bool = False,
                      choices: dict | None = None, mode: str = "upsert", on_conflict: str = "report") -> dict:
    """Dry-run a bundle. Item project values that are clean slugs are references and are checked as before; values that
    are not slug-shaped, or are placeholders, are raw names and go through the same rules as a ticket folder."""
    header = dict(header or {})
    structural = []  # records that cannot even be named are reported as invalid before anything else looks at them
    keep = []
    for n, r in enumerate(recs, 1):
        if isinstance(r, dict) and isinstance(r.get("type"), str) and isinstance(r.get("id"), (str, int)) and not isinstance(r.get("id"), bool):
            keep.append(r)
        else:
            structural.append({"index": n, "errors": ["a record needs a text type and an id"]})
    recs = keep
    source = header.get("source") or "pm"
    doc, err = rules.load_safe(st)
    cfg = rules.source_config(doc, source)
    exists = {p["id"] for p in st.query("project")}
    declared = {r["id"] for r in recs if r.get("type") == "project"}
    dirty = [r for r in recs if r.get("type") == "item" and _dirty(r.get("project"), cfg)]
    out = list(recs)
    xi = {"source": {"kind": "bundle", "namespace": source, "bundle": header.get("id") or "bundle"}, "projects_found": [],
          "skipped": [], "warnings": [], "blocking": [], "tombstoned": [], "interactive": interactive, "allow_new": allow_new}
    if dirty:
        tickets = [{**r, f"x-{source}": {**(r.get(f"x-{source}") or {}), "project_raw": str(r.get("project") or "")}} for r in dirty]
        res = resolve(source, tickets, cfg, exists | declared, {t["slug"]: t for t in doc["tombstones"]},
                      interactive=interactive, allow_new=allow_new, choices=choices or {})
        drop = {r["ref"] if r.get("ref") else records.ref_of(r) for r in dirty}
        fresh = [p for p in res["projects"] if p["id"] not in declared]  # a project the bundle declares is not emitted twice
        out = [r for r in recs if (r.get("ref") or records.ref_of(r)) not in drop] + fresh + res["items"]
        xi.update(projects_found=res["rows"], warnings=res["warnings"], blocking=res["blocking"], tombstoned=res["tombstoned"])
    pl = interchange.plan(st, out, {**header, "x-import": xi}, mode, on_conflict)
    if structural:
        pl["errors"] = [*structural, *pl["errors"]]
        pl["counts"]["invalid"] = len(pl["errors"])
    pl["payload"] = {"kind": "bundle", "header": header, "records": recs, "interactive": interactive, "allow_new": allow_new, "mode": mode}
    pl["header"] = header
    return _finish(st, pl, doc, err, cfg)


def replan(st, staged: dict) -> dict:
    """Re-run a staged plan against the current store, rules and the choices saved with it."""
    p = staged["payload"]
    ch = staged.get("choices") or {}
    if p["kind"] == "ticket-folder":
        return build_ticket_plan(st, None, interactive=True, allow_new=p.get("allow_new", False), choices=ch, mode=p.get("mode", "upsert"),
                                 scanned=p["scan"])
    return build_bundle_plan(st, p["header"], p["records"], interactive=True, allow_new=p.get("allow_new", False), choices=ch,
                             mode=p.get("mode", "upsert"))


# ---------- staged plans ----------
def plans_dir(st) -> Path:
    """Where staged plans live: inside the workspace but not indexed (they are JSON, records are Markdown)."""
    return st.ws / "inbox" / "plans"


def _plan_path(st, plan_id: str) -> Path:
    if not _PLAN_ID.fullmatch(plan_id or ""):
        raise PMError("NOT_FOUND", "There is no staged plan with that id.", "List plans with: pm import --plans")
    return plans_dir(st) / f"{plan_id}.json"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def purge_expired(st) -> int:
    """Delete pending plans past their expiry; applied plans are kept as history. Returns how many were removed."""
    n = 0
    d = plans_dir(st)
    for f in d.glob("plan-*.json") if d.exists() else []:
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if doc.get("state") == "pending" and doc.get("expires", "") < now():
            f.unlink()
            n += 1
    return n


def stage(st, pl: dict, actor: Actor, interactive: bool = True) -> dict:
    """Save a dry-run plan so a person can review it at /import/plans/<id>. Expires after PLAN_DAYS days."""
    st.guard()
    purge_expired(st)
    pid = f"plan-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(2)}"
    t = datetime.now(timezone.utc)
    doc = {"id": pid, "created": _iso(t), "expires": _iso(t + timedelta(days=PLAN_DAYS)), "state": "pending", "by": actor.name,
           "payload": pl["payload"], "choices": {}, "counts": pl["counts"], "source": (pl.get("source") or {})}
    records.atomic_write(_plan_path(st, pid), json.dumps(doc, default=str, indent=1))
    st.event(actor, "import.stage", None, {"plan_id": pid, "counts": pl["counts"], "source": pl.get("source")})
    return doc


def load_plan(st, plan_id: str) -> dict:
    """Read a staged plan. `expired` is set when it is pending and past its date."""
    f = _plan_path(st, plan_id)
    if not f.exists():
        raise PMError("NOT_FOUND", "There is no staged plan with that id.", "It may have expired. Run the check again.")
    doc = json.loads(f.read_text(encoding="utf-8"))
    doc["expired"] = doc.get("state") == "pending" and doc.get("expires", "") < now()
    return doc


def _save_plan(st, doc: dict) -> None:
    out = {k: v for k, v in doc.items() if k != "expired"}
    records.atomic_write(_plan_path(st, doc["id"]), json.dumps(out, default=str, indent=1))


def save_choices(st, plan_id: str, choices: dict) -> dict:
    """Store the review-page choices with the plan (not yet as rules: applying does that)."""
    with st.lock():
        doc = load_plan(st, plan_id)
        if doc["state"] != "pending" or doc["expired"]:
            raise PMError("CONFLICT", "This plan can no longer be changed.", "Run the check again.")
        doc["choices"] = choices
        _save_plan(st, doc)
    return doc


def parse_choices(rows: list[dict], form: dict) -> dict:
    """Turn the review form into choices. Field `choice-<n>` holds one of: '' (none), unsorted, ignore, existing:<slug>,
    create:<slug>; `key-<n>` holds the normalised raw string it applies to. A create choice takes its title and group from
    the row's candidate with that slug. Strings are matched, never evaluated."""
    out: dict = {}
    by_key = {r["key"]: r for r in rows}
    n = 0
    while f"key-{n}" in form:
        key, val = form[f"key-{n}"], (form.get(f"choice-{n}") or "").strip()
        n += 1
        if not val or key not in by_key:
            continue
        act, _, slug = val.partition(":")
        if act in ("unsorted", "ignore"):
            out[key] = {"action": act}
        elif act in ("existing", "create") and rules.SLUG.fullmatch(slug):
            ch = {"action": act, "slug": slug}
            cand = next((c for c in by_key[key].get("candidates", []) if c["slug"] == slug), None)
            if act == "create":
                ch["title"] = (cand or {}).get("title") or by_key[key]["raw"]
                if (cand or {}).get("group"):
                    ch["group"] = cand["group"]
            out[key] = ch
        else:
            raise PMError("VALIDATION", f"The choice {val!r} is not one of the offered choices.")
    return out


def apply_plan(st, plan_id: str, actor: Actor, choices: dict | None = None) -> dict:
    """Apply a staged plan as a human: save the review choices as rules, apply the records, mark the plan applied."""
    actor.require_human("Applying an import", "Open the plan in the web UI and apply it there, or: pm import --plan <id> --apply --as-human --yes")
    with st.lock():
        doc = load_plan(st, plan_id)
        if doc["state"] != "pending":
            raise PMError("CONFLICT", f"This plan is already {doc['state']}.")
        if doc["expired"]:
            raise PMError("CONFLICT", "This plan has expired. Run the check again.")
        if choices is not None:
            doc["choices"] = choices
        pl = replan(st, doc)
        res = interchange.apply(st, pl, actor, doc["payload"].get("header", {}).get("id") or "bundle-ticket-folder", plan_id=plan_id)
        saved = rules.apply_choices(st, actor, (pl.get("source") or {}).get("namespace") or "brain", pl["projects_found"], doc["choices"])
        doc.update(state="applied", applied_at=now(), applied_by=actor.name, applied=res, counts=pl["counts"], rules_saved=saved)
        _save_plan(st, doc)
    return {"plan_id": plan_id, "applied": res, "counts": pl["counts"], "rules_saved": saved}


def list_plans(st) -> list[dict]:
    """Pending, unexpired staged plans, newest first, for the Import page (so a plan staged by the CLI can be opened)."""
    out = []
    d = plans_dir(st)
    for f in sorted(d.glob("plan-*.json"), reverse=True) if d.exists() else []:
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if doc.get("state") == "pending" and doc.get("expires", "") >= now():
            out.append({"id": doc["id"], "created": doc["created"], "expires": doc["expires"], "by": doc.get("by"),
                        "counts": doc.get("counts") or {}, "source": doc.get("source") or {}})
    return out


def discard(st, plan_id: str, actor: Actor) -> None:
    """Throw a pending plan away (it changed nothing, so any actor may)."""
    with st.lock():
        doc = load_plan(st, plan_id)
        if doc["state"] == "pending":
            doc["state"] = "discarded"
            _save_plan(st, doc)
            st.event(actor, "import.discard", None, {"plan_id": plan_id})


def history(st, limit: int = 200) -> list[dict]:
    """One row per applied import, newest first, from the `import.apply` events (the log holds the detail)."""
    rows = []
    for e in st.events(5000):
        if e["action"] == "import.apply":
            d = e.get("detail") or {}
            plan_id = d.get("plan_id")
            has_plan = bool(plan_id) and _PLAN_ID.fullmatch(plan_id) and _plan_path(st, plan_id).exists()
            rows.append({"at": e["ts"], "by": e["actor"], "source": d.get("source") or {}, "counts": d.get("counts") or {},
                         "kept_local": d.get("kept_local", 0), "skipped_files": d.get("skipped_files", 0),
                         "plan_id": plan_id if has_plan else None, "bundle": d.get("bundle")})
        if len(rows) >= limit:
            break
    return rows


def last_sync(st) -> dict | None:
    """The most recent applied import that came from a folder, for the Import page."""
    return next((r for r in history(st) if (r["source"] or {}).get("kind") == "ticket-folder"), None)
