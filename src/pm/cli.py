"""The `pm` command line. Every command accepts --json and prints exactly one JSON document on stdout."""

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, importing, interchange, lifecycle, rules, sample
from .adapters import ticket_folder
from .errors import Actor, PMError
from .store import ITEM_STATUSES, Store

ENVELOPE = {"success": {"ok": True, "data": "...", "warnings": [], "events": ["evt-..."]},
            "failure": {"ok": False, "error": {"code": "GATE_HUMAN_ONLY", "message": "...", "hint": "..."}}}
GATED_FOR_AGENTS = ["item set ready=true", "item move <id> done", "gate approve|reject", "import --apply", "question answer",
                    "trash purge", "trash restore"]
_STATE: dict = {"store": None, "warnings": []}


class _Parser(argparse.ArgumentParser):
    """An argument parser that raises a usage error instead of printing and exiting, so --json callers get a JSON document."""

    def error(self, message):
        raise PMError("USAGE", message, "Run: pm help --json")

EXIT_CODES = {0: "ok", 1: "unexpected error", 2: "usage", 3: "validation failed", 4: "refused by a human gate",
              5: "not found", 6: "conflict", 7: "storage guard failed", 8: "read-only: the record belongs to its source"}


def _coerce(v: str):
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none", ""):
        return None
    return v


def _parse_kv(pairs: list[str]) -> dict:
    out = {}
    for p in pairs:
        if "=" not in p:
            raise PMError("USAGE", f"Expected field=value, got {p!r}.")
        k, v = p.split("=", 1)
        out[k] = [t for t in v.split(",") if t] if k in ("tags", "depends_on") else _coerce(v)
    return out


def _actor(args) -> Actor:
    name = args.actor or os.environ.get("PM_ACTOR") or "agent"
    if os.environ.get("PM_ACTOR_CLASS", "agent") != "agent" and not getattr(args, "as_human", False):
        _STATE["warnings"].append("PM_ACTOR_CLASS is ignored: the class human needs --as-human on the command line.")
    if getattr(args, "as_human", False):
        if not (args.yes or (sys.stdin.isatty() and input("Act as a human at a gate? Type yes: ").strip() == "yes")):
            raise PMError("GATE_HUMAN_ONLY", "--as-human needs an interactive confirmation or --yes.",
                          "This is a soft control: it records the actor and marks the change as unattested.")
        return Actor(name if args.actor or os.environ.get("PM_ACTOR") else "human", "human", "cli")
    return Actor(name, "agent", "cli")


def _store() -> Store:
    """One Store per command run, so the event ids it wrote can be reported in the JSON envelope."""
    if _STATE["store"] is None:
        _STATE["store"] = Store()
    return _STATE["store"]


# ---------- command handlers: each returns (data, human_text) ----------
def c_init(a):
    return _store().init(a.confirm_storage), "Storage initialised."


def c_status(a):
    s = _store().status()
    return s, f"{s['projects']} projects, {s['items']} items, {s['pending_gates']} pending gates."


def c_doctor(a):
    st = _store()
    chk = st.storage_check()
    problems = []
    try:
        st.guard()
    except PMError as e:
        problems.append(e.message)
    problems += [f"module {m['path']}: {m['error']}" for m in st.registry.errors]
    bad = st.unreadable()
    problems += [f"unreadable record {u['path']}: {u['message']}" for u in bad]
    unatt = st.unattested() if chk["sentinel"] or st.ws.exists() else []
    text = ("" if a.quiet else "ok") if not problems else "; ".join(problems)
    if unatt:
        text += f"\n{len(unatt)} unattested change(s): " + ", ".join(u["ref"] for u in unatt)
    return {"ok": not problems, "problems": problems, "unreadable": bad, "unattested": unatt, "storage": chk}, text


def c_reindex(a):
    r = _store().reindex_report()
    text = f"Indexed {r['records']} records." + "".join(f"\nunreadable: {u['path']}: {u['message']}" for u in r["unreadable"])
    return r, text


def c_module_list(a):
    m = _store().registry.summary()
    return m, "\n".join(f"{x['id']:10} {x['version']:8} {x['title']}" for x in m)


def c_project_list(a):
    st = _store()
    rows = lifecycle.project_rows(st, a.show, a.query or "", a.sort, include_system=True)
    text = "\n".join(f"{r['id']:28} {r.get('module') or '-':9} {r['stage'] or '-':14} {r['total']:3} items"
                     f"{'  hidden' if r.get('hidden') else ''}{'  ' + r['status'] if r['status'] not in ('active', 'paused') else ''}" for r in rows)
    return rows, text


def c_project_show(a):
    st = _store()
    p = st.project(a.slug)
    return {**st.project_summary(p), "stages": st.registry.stages(p), "gates": st.gates(a.slug), "body": p.get("body", ""),
            "spec": st.project_spec(a.slug)}, p["title"]


def c_project_new(a):
    body = lifecycle.starting_body(a.body or "", a.outline) if (a.outline or a.body) else ""
    p = _store().project_new(a.slug, a.title or a.slug, _actor(a), a.module, a.type, a.autonomy, body,
                             method=a.method, group=a.group)
    return p, f"Created project {p['id']}."


def c_project_set(a):
    r = _store().project_set(a.slug, _parse_kv(a.fields), _actor(a), dry_run=a.dry_run)
    if a.dry_run:
        st = r.get("stage")
        return r, "Would change: " + (", ".join(r["changed"]) or "nothing") + (
            f". Phase {st['current']} becomes {st['new']}." if st else ".")
    return r, f"Updated project {r['id']}."


def c_project_hide(a):
    p = lifecycle.hide(_store(), a.slug, _actor(a))
    return p, f"Hid project {p['id']}."


def c_project_unhide(a):
    p = lifecycle.unhide(_store(), a.slug, _actor(a))
    return p, f"Project {p['id']} is visible again."


def c_project_archive(a):
    st = _store()
    prev = lifecycle.archive_preview(st, a.slug)
    r = lifecycle.archive(st, a.slug, _actor(a), dry_run=a.dry_run)
    if a.dry_run:
        return r, f"Would archive {a.slug}: {len(prev['pending_gates'])} pending gate(s) stay pending, {prev['open_items']} open item(s)."
    return r, f"Archived {a.slug}." + (f" {len(prev['pending_gates'])} pending gate(s) stay pending." if prev["pending_gates"] else "")


def c_project_restore(a):
    p = lifecycle.restore(_store(), a.slug, _actor(a))
    return p, f"Restored {p['id']} to {p['status']}."


def c_project_trash(a):
    r = lifecycle.trash_project(_store(), a.slug, _actor(a), a.confirm, a.dry_run)
    if a.dry_run:
        return r, (f"Would trash {a.slug}: {r['items']} item(s), {r['pm_owned_items']} only in this app, {r['pending_gates']} pending gate(s). "
                   + ("Typed slug required (--confirm)." if r["needs_typed_slug"] else "") + " " + lifecycle.SOURCE_NOTE)
    return r, f"Trashed {a.slug} as {r['id']}. {lifecycle.SOURCE_NOTE}"


def c_project_merge(a):
    st, actor = _store(), _actor(a)
    if a.undo:
        r = lifecycle.merge_undo(st, a.undo, actor, force=a.force, dry_run=a.dry_run)
        return r, (f"Would restore {len(r['restorable'])} record(s); {len(r['changed'])} changed, {len(r['missing'])} missing." if a.dry_run
                   else f"Undid merge {a.undo}: {len(r['restorable'])} record(s) returned to {r['from']}.")
    if not a.source or not a.into:
        raise PMError("USAGE", "Merge needs a project to merge and a project to merge into.", "pm project merge <from> <into> [--dry-run]")
    r = lifecycle.merge(st, a.source, a.into, actor, a.dry_run)
    if a.dry_run:
        return r, f"Would move {r['total']} record(s) from {a.source} into {a.into}; {len(r['stage_cleared'])} stage value(s) cleared."
    return r, f"Merged {a.source} into {a.into} ({r['moved']} records). Undo: pm project merge --undo {r['merge_id']}"


def c_project_log(a):
    p = _store().project_log(a.slug, a.text, _actor(a))
    return p, f"Logged on {p['id']}."


def c_trash_list(a):
    rows = lifecycle.trash_entries(_store())
    return rows, "\n".join(f"{r['id']:40} {r.get('reason', ''):6} {r.get('items', 0):3} items  {r.get('trashed_at', '')}" for r in rows)


def c_trash_restore(a):
    r = lifecycle.trash_restore(_store(), a.id, _actor(a), a.dry_run)
    if a.dry_run:
        return r, ("Conflicts: " + "; ".join(r["conflicts"])) if r["conflicts"] else "No conflicts."
    return r, f"Restored {r['id']} from the trash."


def c_trash_purge(a):
    r = lifecycle.trash_purge(_store(), a.id, _actor(a), a.confirm, a.dry_run)
    if a.dry_run:
        return r, f"Would delete {len(r['files'])} file(s), {r['bytes']} bytes."
    return r, f"Purged {r['entry']}: {len(r['files'])} file(s) removed."


def c_project_stage(a):
    r = _store().stage_next(a.slug, _actor(a))
    return r, ("Advanced." if r["advanced"] else f"Gate {r['gate']['id']} is pending a human decision.")


def c_item_list(a):
    st = _store()
    rows = st.items(a.project, a.status, None if a.ready is None else a.ready == "true", include_archived=a.include_archived)
    rows = [r for r in rows if (not a.stage or r.get("stage") == a.stage) and (not a.assignee or r.get("assignee") == a.assignee)
            and (not a.tag or a.tag in (r.get("tags") or [])) and (not a.kind or r.get("kind") == a.kind)
            and (a.blocked is None or bool(r.get("blocked")) == (a.blocked == "true"))]
    return rows, "\n".join(f"{r['ref']:18} {r['status']:12} {r['priority']} {r['title'][:60]}" for r in rows)


def c_item_show(a):
    r = _store().find_item(a.id)
    return r, f"{r['ref']} {r['title']}"


def c_item_add(a):
    f = {"kind": a.kind, "priority": a.priority, "stage": a.stage, "body": a.body, "assignee": a.assignee,
         "tags": a.tag or None, "task_type": a.task_type, "status": a.status, "space": a.space,
         "depends_on": a.depends_on or None, "thinking_tool": a.thinking_tool}
    if a.estimate:
        unit, _, val = a.estimate.partition(":")
        f["estimate"] = {"unit": unit, "value": float(val)}
    r = _store().item_new(a.project, a.title, _actor(a), **f)
    return r, f"Created {r['ref']} (ready: false)."


def c_item_set(a):
    r = _store().item_set(a.id, _parse_kv(a.fields), _actor(a))
    return r, f"Updated {r['ref']}."


def c_item_claim(a):
    r = _store().item_claim(a.id, _actor(a))
    return r, f"{r['ref']} is now claimed by {r['assignee']}."


def c_mode(a):
    st = _store()
    if a.mode:
        st.set_mode(a.mode, _actor(a))
    return {"mode": st.mode()}, st.mode()


def c_item_link(a):
    r = _store().item_link(a.id, a.rel, a.ref, _actor(a))
    return r, f"Linked {r['ref']} {a.rel} {a.ref}."


def c_item_next(a):
    r = _store().item_next(a.project)
    return r, (f"{r['ref']} {r['title']}" if r else "No item is eligible.")


def c_item_move(a):
    r = _store().item_set(a.id, {"status": a.status}, _actor(a))
    return r, f"{r['ref']} is now {r['status']}."


def c_item_log(a):
    r = _store().item_log(a.id, a.text, _actor(a))
    return r, f"Logged on {r['ref']}."


def c_decision_add(a):
    d = _store().decision_new(a.title, a.label, _actor(a), a.project, a.body or "", a.supersedes, space=a.space)
    return d, f"Decision {d['id']} recorded ({d['label']})."


def c_note_add(a):
    n = _store().note_new(a.title, _actor(a), a.body or "", a.tag or None, a.space, a.project)
    return n, f"Note {n['id']} added."


def c_note_search(a):
    rows = _store().note_search(a.text, a.tag or None)
    return rows, "\n".join(f"{r['id']} {r['title']}" for r in rows) or "No notes match."


def c_archive_put(a):
    f = Path(a.file)
    if f.is_symlink() or not f.is_file():
        raise PMError("VALIDATION", f"{a.file} is not a regular file.")
    r = _store().artifact_put(f.read_bytes(), f.name, _actor(a), a.tag or None, a.caption or "", a.retention or "keep")
    return r, f"Archived {r['id']} ({r['media_type']}, {r['size']} bytes)."


def c_archive_list(a):
    rows = _store().query("artifact")
    return rows, "\n".join(f"{r['id']} {r['media_type']:20} {r['size']:9} {r['filename']}" for r in rows) or "The archive is empty."


def c_archive_verify(a):
    r = _store().artifact_verify()
    return r, f"Checked {r['checked']}: {len(r['corrupt'])} corrupt, {len(r['missing'])} missing."


def c_gate_list(a):
    rows = _store().gates(a.project, "pending" if a.pending else None)
    return rows, "\n".join(f"{r['id']} {r['status']:9} {r['project']:20} {r['title']}" for r in rows)


def c_gate_request(a):
    g = _store().gate_request(a.project, a.title, _actor(a), a.stage, a.evidence or [])
    return g, f"Gate {g['id']} requested."


def c_gate_decide(approve):
    def run(a):
        g = _store().gate_decide(a.id, approve, _actor(a), getattr(a, 'reason', None))
        return g, f"Gate {g['id']} {g['status']}."
    return run


def c_question_add(a):
    q = _store().question_new(a.text, _actor(a), a.project, a.body or "", a.about)
    return q, f"Question {q['id']} added."


def c_question_list(a):
    rows = _store().questions("open" if a.open else None)
    return rows, "\n".join(f"{r['id']} {r['status']:9} {r['title']}" for r in rows) or "No questions."


def c_question_answer(a):
    q = _store().question_answer(a.id, a.answer, _actor(a))
    return q, f"Question {q['id']} answered."


def _import_text(pl: dict, applied: bool) -> str:
    """The dry-run or apply summary a person reads: header, counts, kept local fields, project decisions, skipped files."""
    src = pl.get("source") or {}
    lines = []
    if src.get("kind") == "ticket-folder":
        where = f"Folder {src.get('folder')}"
        if src.get("branch") or src.get("commit"):
            where += f", branch {src.get('branch') or 'unknown'}, commit {src.get('commit') or 'unknown'}"
        lines.append(where)
    c = pl["counts"]
    lines.append(f"{'Applied' if applied else 'Dry run'}: create {c['create']}, update {c['update']}, skip {c['skip']}, invalid {c['invalid']}")
    if pl.get("kept_local"):
        lines.append(f"kept {pl['kept_local']} local field{'s' if pl['kept_local'] != 1 else ''}")
    if pl.get("projects_found"):
        lines.append("Projects found:")
        for r in pl["projects_found"]:
            lines.append(f"  {r['status']:11} {r['raw'] or '(empty)'!r:40} {r['tickets']} ticket(s)" + (f" -> {r['final']}" if r.get("final") else "") + f"  {r['reason']}")
    for t in pl.get("tombstoned") or []:
        lines.append(f"Tombstoned: {t['slug']} ({t['tickets']} ticket(s)): {t['reason']}")
    if pl.get("skipped_files"):
        lines.append(f"Skipped {len(pl['skipped_files'])} file(s):")
        lines += [f"  {x['file']}: {x['reason']}" for x in pl["skipped_files"]]
    lines += [f"conflict: {c['ref']} is older than the stored record ({c['incoming_updated']} against {c['stored_updated']})"
              for c in pl.get("conflicts") or []]
    lines += [f"warning: {w}" for w in pl.get("warnings") or []]
    lines += [f"needs a decision: {b}" for b in pl.get("blocking") or []]
    for lp in pl.get("legacy_projects") or []:
        lines.append(f"note: project {lp['slug']} looks like a placeholder ({lp['items']} item(s)); it is left as it is. To move it: {lp['suggest']}")
    return "\n".join(lines)


def _plan_out(pl: dict, summary: bool) -> dict:
    keys = ("source", "projects_found", "skipped_files", "warnings", "blocking", "tombstoned", "kept_local", "legacy_projects",
            "rules_error", "dry_run_only", "lazy_projects", "conflicts")
    out = {"counts": pl["counts"], "errors": pl["errors"], "operations": pl["operations"] if not summary else [], "applied": None}
    out.update({k: pl.get(k) for k in keys})
    return out


def _conflict_check(pl: dict, out: dict) -> None:
    """Exit 6 when an incoming record is older than the stored one and the caller has not said what to do about it."""
    if pl.get("unresolved_conflicts"):
        raise PMError("CONFLICT", f"{pl['unresolved_conflicts']} record(s) are older than what is stored.",
                      "Choose: pm import <path> --on-conflict skip (keep stored) or --on-conflict newer (the later record wins).",
                      details={"counts": out["counts"], "conflicts": pl["conflicts"][:20]})


def c_import(a):
    st = _store()
    actor = _actor(a)
    if a.plans:
        rows = importing.history(st)
        return rows, "\n".join(f"{r['at']} {r['by']:12} {r['counts']}" for r in rows) or "No import has been applied yet."
    if a.plan:  # the twin of the web review page: show or apply a staged plan
        doc = importing.load_plan(st, a.plan)
        if a.apply:
            r = importing.apply_plan(st, a.plan, actor)
            return {**r, "applied": r["applied"]}, f"Applied plan {a.plan}: {r['applied']}"
        pl = importing.replan(st, doc)
        out = _plan_out(pl, a.summary)
        return {**out, "plan_id": doc["id"], "review_url": f"/import/plans/{doc['id']}", "state": doc["state"], "expired": doc["expired"]}, \
            _import_text(pl, False) + f"\nReview: /import/plans/{doc['id']}"
    pmap = ticket_folder.load_map(a.project_map) if a.project_map else None
    pre_warn = ["--project-map is deprecated; run: pm rules import-map <file> once, then drop the option."] if a.project_map else []
    if a.dry_run and (a.apply or a.plan):
        raise PMError("USAGE", "--dry-run and --apply cannot be used together.", "A dry run is the default; leave --dry-run out to apply.")
    if a.profile in ("brain", "ticket-folder"):
        pl = importing.build_ticket_plan(st, a.path, interactive=a.interactive or a.stage, allow_new=a.allow_new_projects, project_map=pmap)
    else:
        if a.stdin:
            header, recs = interchange.read_bundle(text=sys.stdin.read())
        else:
            header, recs = interchange.read_bundle(path=a.path)
        rejected = interchange.quarantine(st, header, recs, Path(a.path).name if a.path else "stdin")
        if rejected:
            pre_warn += [f"Kept in the rejected folder with a note: {n}" for n in rejected]
        pl = importing.build_bundle_plan(st, header, recs, interactive=a.interactive or a.stage, allow_new=a.allow_new_projects,
                                         on_conflict=a.on_conflict or "report")
    pl["warnings"] = pre_warn + (pl.get("warnings") or [])
    out = _plan_out(pl, a.summary)
    if a.stage:
        if pl["errors"] or pl.get("dry_run_only"):
            raise PMError("VALIDATION", "Nothing staged: the check found problems.", details={"errors": pl["errors"][:20], "rules_error": pl.get("rules_error")})
        _conflict_check(pl, out)
        doc = importing.stage(st, pl, actor)
        out.update(plan_id=doc["id"], review_url=f"/import/plans/{doc['id']}", expires=doc["expires"])
        return out, _import_text(pl, False) + f"\nStaged {doc['id']} (expires {doc['expires']}). Review and apply at /import/plans/{doc['id']}"
    if a.apply:
        if pl["errors"] and actor.is_human:
            raise PMError("VALIDATION", "Nothing applied: some records are invalid.", details=pl["errors"][:20])
        out["applied"] = interchange.apply(st, pl, actor, (pl.get("header") or {}).get("id", "adhoc"))
    text = _import_text(pl, bool(a.apply))
    if not a.apply:
        _conflict_check(pl, out)
    if pl["errors"] and not a.apply:
        raise PMError("VALIDATION", f"{len(pl['errors'])} record(s) invalid.", details={"plan": out["counts"], "errors": pl["errors"][:20]})
    return out, text


def c_rules_show(a):
    st = _store()
    doc, err = rules.load_safe(st)
    src = a.source
    eff = {"rules_format": doc["rules_format"], "rules_error": err, "path": "config/import-rules.yaml (in the data directory)",
           "source": src, **{k: v for k, v in rules.source_config(doc, src).items() if k != "projects"},
           "projects": doc["projects"], "tombstones": doc["tombstones"]}
    lines = [f"Rules for source {src}" + (f"  (INVALID FILE: {err}; no rules are in effect)" if err else "")]
    lines.append("placeholders: " + ", ".join(repr(p) for p in eff["placeholders"]))
    lines.append(f"group separator: {eff['group_separator']!r}")
    lines.append("skip files: " + ", ".join(eff["skip_files"]))
    lines += [f"alias  {k!r} -> {v}" for k, v in eff["aliases"].items()] or ["no aliases"]
    lines += [f"ignore {k!r}" for k in eff["ignore"]]
    lines += [f"tombstone {t['slug']} ({t.get('reason')})" for t in eff["tombstones"]]
    return eff, "\n".join(lines)


def c_rules_explain(a):
    r = rules.explain(_store(), a.raw, a.source)
    text = [f"{r['raw']!r} normalises to {r['key']!r}: {r['status']}" + (f", slug {r['slug']}" if r["slug"] else ""), r["reason"]]
    if r["unattended"]:
        text.append("Unattended import: " + r["unattended"])
    if r["interactive"]:
        text.append("Interactive import: " + r["interactive"])
    if r["tickets_in_store"]:
        text.append(f"{len(r['tickets_in_store'])} stored ticket(s) carry this string.")
    return r, "\n".join(text)


def c_rules_alias(a):
    r = rules.set_alias(_store(), _actor(a), a.raw, a.slug, a.source)
    return r, f"Alias {r['key']!r} -> {a.slug}. {len(r['matching'])} stored ticket(s) carry this string; nothing was moved."


def c_rules_ignore(a):
    r = rules.set_ignore(_store(), _actor(a), a.raw, a.source)
    return r, f"Ignoring {r['key']!r}. {len(r['matching'])} stored ticket(s) carry this string; they stay where they are."


def c_rules_remove(a):
    r = rules.remove_rule(_store(), _actor(a), a.kind, a.value, a.source)
    return r, f"Removed the {a.kind} rule for {a.value!r}."


def c_rules_import_map(a):
    r = rules.import_map(_store(), _actor(a), a.file, a.source)
    return r, f"Added {r['aliases_added']} alias(es) and {r['projects_added']} project default(s) to the rules."


def c_sample_status(a):
    r = sample.status(_store())
    return r, ("Sample data is loaded: " + ", ".join(r["projects"])) if r["loaded"] else "Sample data is not loaded."


def c_sample_load(a):
    r = sample.load(_store(), _actor(a))
    return r, f"Loaded the sample project ({r['counts']['create']} records)."


def c_sample_remove(a):
    r = sample.remove(_store(), _actor(a))
    return r, "Moved to the trash: " + ", ".join(x["slug"] for x in r["removed"]) + "."


def c_export(a):
    st = _store()
    if not a.project and not a.all:
        raise PMError("USAGE", "Export needs --project <slug> or --all.", "pm export --project <slug> [--out <dir>]")
    header, recs = interchange.export_project(st, a.project)
    if a.out and a.format != "jsonl":
        interchange.write_dir(header, recs, Path(a.out), st)
        return {"out": a.out, "records": len(recs)}, f"Wrote {len(recs)} records to {a.out}."
    if a.out:
        out = Path(a.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(interchange.to_jsonl(header, recs), encoding="utf-8")
        return {"out": a.out, "records": len(recs)}, f"Wrote {len(recs)} records to {a.out}."
    return {"header": header, "records": recs}, interchange.to_jsonl(header, recs)


def c_inbox_scan(a):
    r = interchange.scan_inbox(_store(), _actor(a))
    return r, f"{len(r['staged'])} waiting, {len(r['rejected'])} moved to the rejected folder." + "".join(f"\n  {x['name']}: {x['why']}" for x in r["rejected"])


def c_schema_list(a):
    return interchange.schema_names(), "\n".join(interchange.schema_names())


def c_schema_print(a):
    return interchange.schema(a.name), json.dumps(interchange.schema(a.name), indent=2)


def c_schema_validate(a):
    from . import records
    rec = records.parse(Path(a.path).read_text(encoding="utf-8"))
    if "type" not in rec:
        rec = json.loads(Path(a.path).read_text(encoding="utf-8"))
    errs = interchange.validate_record(rec)
    if errs:
        raise PMError("VALIDATION", "Record is invalid.", details=errs)
    return {"valid": True}, "valid"


def c_example(a):
    ex = interchange.example(a.type)
    if a.type == "bundle":  # a bundle is JSON lines: the header, then its records
        return ex, interchange.to_jsonl(ex[0], ex[1:])
    return ex, json.dumps(ex, indent=2)


def c_events(a):
    ev = [e for e in _store().events(a.limit, a.actor_filter) if not a.since or e["ts"] >= a.since]
    return ev, "\n".join(f"{e['ts']} {e['actor']:12} {e['action']:16} {e.get('ref') or ''}" for e in ev)


def _describe(parser: argparse.ArgumentParser, path: str = "") -> list[dict]:
    """Walk the argument parser and list every command with its flags (the data behind `pm help --json`)."""
    out = []
    for act in parser._actions:
        if isinstance(act, argparse._SubParsersAction):
            helps = {c.dest: c.help for c in act._choices_actions}
            for name, sp in act.choices.items():
                full = f"{path} {name}".strip()
                kids = _describe(sp, full)
                if kids:
                    out.append({"command": full, "help": helps.get(name) or sp.description or "", "subcommands": [k["command"] for k in kids]})
                    out += kids
                else:
                    args = []
                    for x in sp._actions:
                        if x.dest in ("help", "json", "actor", "as_human", "yes"):
                            continue
                        args.append({"name": x.dest, "flags": list(x.option_strings), "required": bool(x.required) or (not x.option_strings and x.nargs != "?"),
                                     "choices": list(x.choices) if x.choices else None, "default": x.default if x.default not in (None, argparse.SUPPRESS) else None,
                                     "repeatable": isinstance(x, argparse._AppendAction), "help": x.help or ""})
                    out.append({"command": full, "help": helps.get(name) or sp.description or "", "arguments": args})
    return out


def c_help(a):
    cmds = _describe(build_parser())
    data = {"name": "pm", "version": __version__, "commands": cmds,
            "global_flags": [{"flag": "--json", "help": "print one JSON document on stdout"},
                             {"flag": "--actor", "help": "name of the caller; or set PM_ACTOR"},
                             {"flag": "--as-human", "help": "act at human gates; a soft control, recorded as unattested"},
                             {"flag": "--yes", "help": "confirm --as-human without a prompt"}],
            "exit_codes": {str(k): v for k, v in EXIT_CODES.items()}, "envelope": ENVELOPE,
            "human_only_for_agents": GATED_FOR_AGENTS,
            "start_here": ["pm schema list", "pm schema print item", "pm example item", "pm example bundle", "pm item add --project <slug> --title <text>",
                           "pm import <bundle> --dry-run --json"]}
    return data, "\n".join(f"{c['command']:24} {c['help']}" for c in cmds if "arguments" in c)


def c_serve(a):
    import uvicorn
    st = _store()
    st.guard()
    uvicorn.run("pm.app:app", host=a.host, port=a.port, log_level="info")
    return {}, ""


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print one JSON document on stdout")
    common.add_argument("--actor", help="name of the caller (or set PM_ACTOR)")
    common.add_argument("--as-human", action="store_true", help="act at human gates; soft control, recorded as unattested")
    common.add_argument("--yes", action="store_true", help="confirm --as-human without a prompt")

    p = _Parser(prog="pm", description="AI-drivable project management. Add --json for machine output.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(path: str, fn, help_: str, *args):
        parser = sub
        names = path.split()
        for n in names[:-1]:
            parser = _groups[n]
        sp = parser.add_parser(names[-1], parents=[common], help=help_, description=help_)
        for flags, kw in args:
            sp.add_argument(*flags, **kw)
        sp.set_defaults(fn=fn)
        return sp

    _groups: dict = {}

    def group(name: str, help_: str):
        g = sub.add_parser(name, help=help_)
        _groups[name] = g.add_subparsers(dest=f"{name}_cmd", required=True)

    A = lambda *f, **k: (f, k)  # noqa: E731
    add("init", c_init, "create the data directory and sentinel", A("--confirm-storage", action="store_true"))
    add("status", c_status, "counts, pending gates, storage check")
    add("help", c_help, "list every command, flag and exit code (use --json)")
    add("doctor", c_doctor, "check storage guard, module loading, unreadable records and unattested changes", A("--quiet", action="store_true", help="print nothing when healthy"))
    add("reindex", c_reindex, "rebuild the SQLite index from files")
    add("mode", c_mode, "show or set the view lens: contributor or leader", A("mode", nargs="?", choices=["contributor", "leader"]))
    group("module", "modules")
    add("module list", c_module_list, "list loaded modules")
    group("project", "projects")
    add("project list", c_project_list, "list projects", A("--show", default="all", choices=list(lifecycle.SHOW_FILTERS)),
        A("--query", help="match title or slug"), A("--sort", default="title", choices=["title", "last", "open", "group"]))
    add("project show", c_project_show, "show a project with phases and gates", A("slug"))
    add("project new", c_project_new, "create a project", A("slug"), A("--title"), A("--module"), A("--type"),
        A("--autonomy", default="propose", choices=["advise", "propose", "gated"]), A("--body"), A("--method"), A("--group"),
        A("--outline", action="store_true", help="add the ten-section spec outline to the body"))
    add("project set", c_project_set, "set project fields (title, group, module, project_type, method, autonomy, status, hidden, body)",
        A("slug"), A("fields", nargs="+"), A("--dry-run", action="store_true", help="show the effect, including the phase mapping"))
    add("project hide", c_project_hide, "hide a project from the Bridge and counts", A("slug"))
    add("project unhide", c_project_unhide, "show a hidden project again", A("slug"))
    add("project archive", c_project_archive, "archive a project; pending gates stay pending", A("slug"), A("--dry-run", action="store_true"))
    add("project restore", c_project_restore, "restore an archived project", A("slug"))
    add("project trash", c_project_trash, "move a project to the trash (human only)", A("slug"),
        A("--confirm", help="the slug, required when the project holds items that exist only here"), A("--dry-run", action="store_true"))
    add("project merge", c_project_merge, "merge a project into another, or undo a merge", A("source", nargs="?"), A("into", nargs="?"),
        A("--dry-run", action="store_true"), A("--undo", metavar="MERGE_ID"), A("--force", action="store_true", help="with --undo: restore only unchanged records"))
    add("project log", c_project_log, "append a dated note to the project's log", A("slug"), A("text"))
    add("project stage", c_project_stage, "advance a phase; a human-gated phase requests a gate", A("slug"))
    group("trash", "trashed projects")
    add("trash list", c_trash_list, "list trashed projects")
    add("trash restore", c_trash_restore, "restore a trashed project (human only)", A("id", help="trash id or slug"), A("--dry-run", action="store_true"))
    add("trash purge", c_trash_purge, "delete a trashed project for good (human only, CLI only)", A("id"),
        A("--confirm", help="the slug"), A("--dry-run", action="store_true"))
    group("item", "items")
    add("item list", c_item_list, "list items", A("--project"), A("--status", choices=ITEM_STATUSES), A("--ready", choices=["true", "false"]),
        A("--include-archived", action="store_true", help="include items of archived and hidden projects"),
        A("--stage"), A("--assignee"), A("--tag"), A("--kind"), A("--blocked", choices=["true", "false"]))
    add("item show", c_item_show, "show one item", A("id"))
    add("item add", c_item_add, "add an item (always ready:false)", A("--project", required=True), A("--title", required=True),
        A("--kind"), A("--priority", choices=["P1", "P2", "P3"]), A("--stage"), A("--body"), A("--assignee"),
        A("--tag", action="append"), A("--task-type"), A("--estimate", help="unit:value, e.g. tokens:15000"), A("--status", choices=ITEM_STATUSES),
        A("--space", choices=["problem", "solution"]), A("--depends-on", action="append", help="id or ref of an item this one needs first"),
        A("--thinking-tool", help="id of a thinking tool a module offers"))
    add("item set", c_item_set, "set fields (field=value); ready and done are human-only", A("id"), A("fields", nargs="+"))
    add("item move", c_item_move, "move an item to a status", A("id"), A("status", choices=ITEM_STATUSES))
    add("item link", c_item_link, "link an item to another record", A("id"), A("--rel", required=True), A("--ref", required=True))
    add("item next", c_item_next, "the next eligible item: ready, unblocked, dependencies done", A("--project"))
    add("item claim", c_item_claim, "take a ready, unblocked item (sets assignee and in-progress)", A("id"))
    add("item log", c_item_log, "append a dated line to the item's log", A("id"), A("text"))
    group("gate", "human-review gates")
    add("gate list", c_gate_list, "list gates", A("--project"), A("--pending", action="store_true"))
    add("gate request", c_gate_request, "request a human review", A("--project", required=True), A("--title", required=True),
        A("--stage"), A("--evidence", action="append"))
    add("gate approve", c_gate_decide(True), "approve a gate (human only)", A("id"), A("--reason"))
    add("gate reject", c_gate_decide(False), "reject a gate (human only)", A("id"), A("--reason"))
    group("question", "questions that wait for a person")
    add("question add", c_question_add, "ask a question; it appears in the Inbox", A("text"), A("--project"), A("--body"), A("--about"))
    add("question ask", c_question_add, "ask a question; it appears in the Inbox (same as add)", A("text"), A("--project"), A("--body"), A("--about"))
    group("decision", "decisions")
    add("decision add", c_decision_add, "record a decision with its confidence label", A("--title", required=True),
        A("--label", required=True, choices=["confirmed", "provisional", "proposed"]), A("--body"), A("--project"),
        A("--supersedes", help="id of the decision this replaces"), A("--space", choices=["problem", "solution"]))
    group("note", "notes")
    add("note add", c_note_add, "add a note", A("--title", required=True), A("--body"), A("--tag", action="append"),
        A("--space", choices=["problem", "solution"]), A("--project"))
    add("note search", c_note_search, "find notes by text and tags", A("text", nargs="?", default=""), A("--tag", action="append"))
    group("archive", "files kept by content hash")
    add("archive put", c_archive_put, "archive a file", A("file"), A("--tag", action="append"), A("--caption"), A("--retention"))
    add("archive list", c_archive_list, "list archived files")
    add("archive verify", c_archive_verify, "re-hash every archived file")
    add("question list", c_question_list, "list questions", A("--open", action="store_true"))
    add("question answer", c_question_answer, "answer a question (human only)", A("id"), A("answer"))
    add("import", c_import, "dry-run or apply a bundle or ticket folder; --stage saves the plan for web review",
        A("path", nargs="?"), A("--stdin", action="store_true"),
        A("--profile", choices=["native", "brain", "ticket-folder"], default="native"),
        A("--dry-run", action="store_true", help="check only (this is the default; --apply is needed to write)"),
        A("--on-conflict", choices=["skip", "newer"], help="what to do with an incoming record that is older than the stored one"), A("--project-map", help="deprecated: use pm rules import-map"),
        A("--apply", action="store_true"), A("--summary", action="store_true", help="omit per-record operations"),
        A("--stage", action="store_true", help="save the dry-run plan under workspace/inbox/plans and print its review URL"),
        A("--interactive", action="store_true", help="propose decisions for messy names instead of putting them in Unsorted"),
        A("--allow-new-projects", action="store_true", help="unattended: create projects for plain names that do not exist yet"),
        A("--plan", metavar="PLAN_ID", help="show or (with --apply) apply a staged plan"),
        A("--plans", action="store_true", help="list applied imports"))
    group("rules", "import rules (aliases, ignores, tombstones)")
    src = A("--source", default="brain", help="the source the rule belongs to")
    add("rules show", c_rules_show, "print the effective import rules", src)
    add("rules explain", c_rules_explain, "say what an import would do with a raw project string, and why", A("raw"), src)
    add("rules alias", c_rules_alias, "map a raw project string to a project slug (human only)", A("raw"), A("slug"), src)
    add("rules ignore-project", c_rules_ignore, "do not import tickets that carry this raw project string (human only)", A("raw"), src)
    add("rules remove", c_rules_remove, "remove an alias, ignore entry or tombstone (human only)", A("kind", choices=["alias", "ignore", "tombstone"]), A("value"), src)
    add("rules import-map", c_rules_import_map, "convert a draft project map file into rules (human only)", A("file"), src)
    group("sample", "sample data")
    add("sample status", c_sample_status, "say whether the sample project is loaded")
    add("sample load", c_sample_load, "load the sample project (human only)")
    add("sample remove", c_sample_remove, "move the sample project to the trash (human only)")
    add("export", c_export, "export a project (or everything) as a bundle", A("--project"), A("--all", action="store_true", help="every project and record"),
        A("--out", help="a directory (or a file with --format jsonl)"), A("--format", choices=["dir", "jsonl"], default="dir"))
    group("inbox", "files dropped in the inbox")
    add("inbox scan", c_inbox_scan, "check dropped files; refused ones move to rejected with a note (nothing is applied)")
    group("schema", "JSON Schemas")
    add("schema list", c_schema_list, "list schemas")
    add("schema print", c_schema_print, "print a schema", A("name"))
    add("schema validate", c_schema_validate, "validate a record file", A("path"))
    add("example", c_example, "print a valid example record", A("type", choices=interchange.example_types()))
    add("events", c_events, "tail the audit log", A("tail", nargs="?", choices=["tail"]), A("--limit", type=int, default=20), A("--actor-filter"), A("--since", help="only events at or after this timestamp"))
    add("serve", c_serve, "start the web UI and HTTP API", A("--host", default="127.0.0.1"), A("--port", type=int, default=8080))
    return p


def _emit(doc: dict) -> None:
    print(json.dumps(doc, default=str))


def main(argv=None) -> int:
    """Run one command. With --json stdout holds exactly one JSON document; the exit code is stable (see EXIT_CODES)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv
    _STATE.update(store=None, warnings=[])
    try:
        args = build_parser().parse_args(argv)
    except PMError as e:  # a usage error: exit 2, as JSON when asked
        if want_json:
            _emit(e.to_dict())
        else:
            print(f"error [{e.code}]: {e.message}" + (f"\nhint: {e.hint}" if e.hint else ""), file=sys.stderr)
        return e.exit_code
    except SystemExit as e:  # --help and --version exit 0 through argparse itself
        return int(e.code or 0)
    try:
        data, text = args.fn(args)
        if args.cmd == "serve":
            return 0
        if args.json:
            _emit({"ok": True, "data": data, "warnings": _STATE["warnings"], "events": list(_STATE["store"].emitted) if _STATE["store"] else []})
        else:
            for w in _STATE["warnings"]:
                print(f"warning: {w}", file=sys.stderr)
            if text:
                print(text)
        return 0
    except PMError as e:
        if args.json:
            _emit(e.to_dict())
        else:
            print(f"error [{e.code}]: {e.message}" + (f"\nhint: {e.hint}" if e.hint else "") +
                  (f"\n{json.dumps(e.details, default=str)[:600]}" if e.details else ""), file=sys.stderr)
        return e.exit_code
    except Exception as exc:  # anything unexpected is exit 1, with the same envelope
        err = PMError("ERROR", f"Unexpected failure: {type(exc).__name__}: {str(exc)[:200]}", "Run pm doctor, then report the command that failed.")
        if args.json:
            _emit(err.to_dict())
        else:
            print(f"error [{err.code}]: {err.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
