"""The `pm` command line. Every command accepts --json and prints exactly one JSON document on stdout."""

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, interchange, lifecycle
from .adapters import ticket_folder
from .errors import Actor, PMError
from .store import ITEM_STATUSES, Store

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
    if getattr(args, "as_human", False):
        if not (args.yes or (sys.stdin.isatty() and input("Act as a human at a gate? Type yes: ").strip() == "yes")):
            raise PMError("GATE_HUMAN_ONLY", "--as-human needs an interactive confirmation or --yes.",
                          "This is a soft control: it records the actor and marks the change as unattested.")
        return Actor(name if args.actor or os.environ.get("PM_ACTOR") else "human", "human", "cli")
    return Actor(name, "agent", "cli")


def _store() -> Store:
    return Store()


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
    return {"ok": not problems, "problems": problems, "storage": chk}, "ok" if not problems else "; ".join(problems)


def c_reindex(a):
    n = _store().reindex()
    return {"records": n}, f"Indexed {n} records."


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
    return {**st.project_summary(p), "stages": st.registry.stages(p), "gates": st.gates(a.slug), "body": p.get("body", "")}, p["title"]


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
    return rows, "\n".join(f"{r['ref']:18} {r['status']:12} {r['priority']} {r['title'][:60]}" for r in rows)


def c_item_show(a):
    r = _store().find_item(a.id)
    return r, f"{r['ref']} {r['title']}"


def c_item_add(a):
    f = {"kind": a.kind, "priority": a.priority, "stage": a.stage, "body": a.body, "assignee": a.assignee,
         "tags": a.tag or None, "task_type": a.task_type, "status": a.status}
    if a.estimate:
        unit, _, val = a.estimate.partition(":")
        f["estimate"] = {"unit": unit, "value": float(val)}
    r = _store().item_new(a.project, a.title, _actor(a), **f)
    return r, f"Created {r['ref']} (ready: false)."


def c_item_set(a):
    r = _store().item_set(a.id, _parse_kv(a.fields), _actor(a))
    return r, f"Updated {r['ref']}."


def c_item_move(a):
    r = _store().item_set(a.id, {"status": a.status}, _actor(a))
    return r, f"{r['ref']} is now {r['status']}."


def c_item_log(a):
    r = _store().item_log(a.id, a.text, _actor(a))
    return r, f"Logged on {r['ref']}."


def c_gate_list(a):
    rows = _store().gates(a.project, "pending" if a.pending else None)
    return rows, "\n".join(f"{r['id']} {r['status']:9} {r['project']:20} {r['title']}" for r in rows)


def c_gate_request(a):
    g = _store().gate_request(a.project, a.title, _actor(a), a.stage, a.evidence or [])
    return g, f"Gate {g['id']} requested."


def c_gate_decide(approve):
    def run(a):
        g = _store().gate_decide(a.id, approve, _actor(a))
        return g, f"Gate {g['id']} {g['status']}."
    return run


def c_import(a):
    st = _store()
    actor = _actor(a)
    if a.profile == "brain":
        header, recs = ticket_folder.read(a.path, ticket_folder.load_map(a.project_map))
    elif a.stdin:
        header, recs = interchange.read_bundle(text=sys.stdin.read())
    else:
        header, recs = interchange.read_bundle(path=a.path)
    pl = interchange.plan(st, recs, header)
    out = {"counts": pl["counts"], "errors": pl["errors"], "operations": pl["operations"] if not a.summary else [], "applied": None}
    if a.apply:
        if pl["errors"] and actor.is_human:
            raise PMError("VALIDATION", "Nothing applied: some records are invalid.", details=pl["errors"][:20])
        out["applied"] = interchange.apply(st, pl, actor, header.get("id", "adhoc"))
    text = f"{'Applied' if a.apply else 'Dry run'}: {pl['counts']}"
    if pl["errors"] and not a.apply:
        raise PMError("VALIDATION", f"{len(pl['errors'])} record(s) invalid.", details={"plan": out["counts"], "errors": pl["errors"][:20]})
    return out, text


def c_export(a):
    st = _store()
    header, recs = interchange.export_project(st, a.project)
    if a.out:
        interchange.write_dir(header, recs, Path(a.out))
        return {"out": a.out, "records": len(recs)}, f"Wrote {len(recs)} records to {a.out}."
    return {"header": header, "records": recs}, interchange.to_jsonl(header, recs)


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
    return ex, json.dumps(ex, indent=2)


def c_events(a):
    ev = _store().events(a.limit, a.actor_filter)
    return ev, "\n".join(f"{e['ts']} {e['actor']:12} {e['action']:16} {e.get('ref') or ''}" for e in ev)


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

    p = argparse.ArgumentParser(prog="pm", description="AI-drivable project management. Add --json for machine output.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(path: str, fn, help_: str, *args):
        parser = sub
        names = path.split()
        for n in names[:-1]:
            parser = _groups[n]
        sp = parser.add_parser(names[-1], parents=[common], help=help_)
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
    add("doctor", c_doctor, "check storage guard and module loading")
    add("reindex", c_reindex, "rebuild the SQLite index from files")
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
        A("--include-archived", action="store_true", help="include items of archived and hidden projects"))
    add("item show", c_item_show, "show one item", A("id"))
    add("item add", c_item_add, "add an item (always ready:false)", A("--project", required=True), A("--title", required=True),
        A("--kind"), A("--priority", choices=["P1", "P2", "P3"]), A("--stage"), A("--body"), A("--assignee"),
        A("--tag", action="append"), A("--task-type"), A("--estimate", help="unit:value, e.g. tokens:15000"), A("--status", choices=ITEM_STATUSES))
    add("item set", c_item_set, "set fields (field=value); ready and done are human-only", A("id"), A("fields", nargs="+"))
    add("item move", c_item_move, "move an item to a status", A("id"), A("status", choices=ITEM_STATUSES))
    add("item log", c_item_log, "append a dated line to the item's log", A("id"), A("text"))
    group("gate", "human-review gates")
    add("gate list", c_gate_list, "list gates", A("--project"), A("--pending", action="store_true"))
    add("gate request", c_gate_request, "request a human review", A("--project", required=True), A("--title", required=True),
        A("--stage"), A("--evidence", action="append"))
    add("gate approve", c_gate_decide(True), "approve a gate (human only)", A("id"))
    add("gate reject", c_gate_decide(False), "reject a gate (human only)", A("id"))
    add("import", c_import, "dry-run or apply a bundle or ticket folder", A("path", nargs="?"), A("--stdin", action="store_true"),
        A("--profile", choices=["native", "brain"], default="native"), A("--project-map", help="YAML alias and module map"),
        A("--apply", action="store_true"), A("--summary", action="store_true", help="omit per-record operations"))
    add("export", c_export, "export a project as a bundle", A("--project", required=True), A("--out"))
    group("schema", "JSON Schemas")
    add("schema list", c_schema_list, "list schemas")
    add("schema print", c_schema_print, "print a schema", A("name"))
    add("schema validate", c_schema_validate, "validate a record file", A("path"))
    add("example", c_example, "print a valid example record", A("type", choices=interchange.TYPES[:3]))
    add("events", c_events, "tail the audit log", A("--limit", type=int, default=20), A("--actor-filter"))
    add("serve", c_serve, "start the web UI and HTTP API", A("--host", default="127.0.0.1"), A("--port", type=int, default=8080))
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        data, text = args.fn(args)
        if args.cmd == "serve":
            return 0
        if args.json:
            print(json.dumps({"ok": True, "data": data, "warnings": []}, default=str))
        elif text:
            print(text)
        return 0
    except PMError as e:
        if getattr(args, "json", False):
            print(json.dumps(e.to_dict(), default=str))
        else:
            print(f"error [{e.code}]: {e.message}" + (f"\nhint: {e.hint}" if e.hint else "") +
                  (f"\n{json.dumps(e.details, default=str)[:600]}" if e.details else ""), file=sys.stderr)
        return e.exit_code


if __name__ == "__main__":
    sys.exit(main())
