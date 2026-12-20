"""Web screens for the project lifecycle (screens S2 to S4, S7 to S9). Web sessions are class 'human'.

Every state change is a POST that redirects (303) to a GET with a notice code; confirmation pages are their own
GET routes. Each action calls the same function in `lifecycle` or `Store` that its CLI and API twin calls.
"""

from fastapi import APIRouter, Request

from . import lifecycle, records
from .errors import PMError
from .store import ITEM_STATUSES, is_mirrored
from .hardening import web_actor
from .ui import redirect, render, safe_path, store

router = APIRouter()

AUTONOMY_COPY = {
    "advise": "Agents may only read and comment. Nothing is created or changed by an agent.",
    "propose": "Agents may create items in backlog or review. A human decides everything else. This is the default.",
    "gated": "Agents may start items a human marked ready, and everything they finish stops at review.",
}
# The CLI command each web action calls, shown as a quiet line under its form. A test parses every one of them
# with the real argument parser, so a renamed command breaks the test instead of the page.
TWINS = {
    "new": 'pm project new <slug> --title "..." --module <module> --type <type> --autonomy propose --group <group>',
    "edit": "pm project set <slug> title=... group=... module=... project_type=... method=... autonomy=... status=... body=...",
    "hide": "pm project hide <slug>",
    "unhide": "pm project unhide <slug>",
    "archive": "pm project archive <slug>",
    "restore": "pm project restore <slug>",
    "trash": "pm project trash <slug> --confirm <slug> --as-human --yes",
    "merge": "pm project merge <slug> <target> --as-human --yes",
    "merge-undo": "pm project merge --undo <merge-id> --as-human --yes",
    "untrash": "pm trash restore <slug> --as-human --yes",
    "log": 'pm project log <slug> "..."',
    "item": 'pm item add --project <slug> --title "..." --estimate tokens:10000',
    "move": "pm item set <ref> project=<slug> --as-human --yes",
}
BULK_LABEL = {"hide": "Hide", "archive": "Archive", "trash": "Trash", "merge": "Merge into"}


async def form_dict(request: Request) -> dict:
    """The submitted form as a plain dict (first value of each field)."""
    return {k: v for k, v in (await request.form()).items() if isinstance(v, str)}


def slugs_from(request: Request) -> list[str]:
    """Selected slugs from repeated or comma-separated `slugs` query parameters, in order, without duplicates."""
    out = [s.strip() for chunk in request.query_params.getlist("slugs") for s in chunk.split(",") if s.strip()]
    return list(dict.fromkeys(out))


def spec_sections(body: str) -> tuple[list[dict], list[str]]:
    """Split a project body into spec sections at '## ' headings (a line scan), and pull out the Log lines."""
    sections: list[dict] = [{"heading": "", "text": []}]
    log: list[str] = []
    in_log = False
    for ln in (body or "").splitlines():
        if ln.startswith("## "):
            in_log = ln[3:].strip().lower() == "log"
            if not in_log:
                sections.append({"heading": ln[3:].strip(), "text": []})
            continue
        if in_log:
            if ln.startswith("- "):
                log.append(ln[2:])
        else:
            sections[-1]["text"].append(ln)
    out = [{"heading": s["heading"], "text": "\n".join(s["text"]).strip()} for s in sections]
    return [s for s in out if s["heading"] or s["text"]], log


def module_choices(st) -> list[dict]:
    return [{"id": m["id"], "title": m["title"]} for m in st.registry.summary()]


def type_choices(st, module: str | None) -> list[dict]:
    """Project types of a module (the generic type for no module) with their phase lists, for the select and preview."""
    return [{"id": pt["id"], "title": pt["title"], "stages": pt.get("stages", [])}
            for pt in st.registry.project_types() if pt["module"] == (module or None)]


def field_errors(e: PMError) -> dict:
    """Map a PMError to {field: message}; an error with no field goes under '_' (shown above the form)."""
    d = e.details if isinstance(e.details, dict) else {}
    return {d.get("field") or "_": e.message}


def form_context(st, values: dict, errors: dict | None = None, **extra) -> dict:
    """Shared context for the create and edit forms: module and type choices for the chosen module, its phases and methods."""
    module = values.get("module") or None
    types = type_choices(st, module)
    chosen = next((t for t in types if t["id"] == values.get("project_type")), types[0] if types else None)
    return {"values": values, "errors": errors or {}, "modules": module_choices(st), "types": types, "chosen_type": chosen,
            "methods": st.registry.methods(module), "autonomy_copy": AUTONOMY_COPY, "groups": sorted({p.get("group") for p in st.query("project") if p.get("group")}),
            "twins": TWINS, **extra}


# ---------- S2a: project list ----------
@router.get("/projects")
def projects_list(request: Request):
    st = store()
    show = request.query_params.get("show", "active")
    show = show if show in lifecycle.SHOW_FILTERS else "active"
    q, sort = request.query_params.get("q", "")[:80], request.query_params.get("sort", "title")
    rows = lifecycle.project_rows(st, show, q, sort)
    anything = any(not p.get("system") for p in st.query("project"))
    return render(request, "projects.html", page="projects", projects=rows, show=show, q=q, sort=sort, filters=lifecycle.SHOW_FILTERS,
                  any_projects=anything, trash_count=len(lifecycle.trash_entries(st)), twins=TWINS)


# ---------- S3: new project ----------
def _new_values(source) -> dict:
    keys = ("title", "slug", "module", "project_type", "method", "autonomy", "group", "description", "outline")
    v = {k: (source.get(k) or "") for k in keys}
    v["autonomy"] = v["autonomy"] or "propose"
    return v


@router.get("/projects/new")
def project_new_form(request: Request):
    q = request.query_params
    values = _new_values(q)
    if not q:  # a first visit: the outline box starts ticked; a reload keeps whatever the person chose
        values["outline"] = "on"
    return render(request, "project_new.html", page="projects", **form_context(store(), values))


@router.post("/projects/new")
async def project_new_submit(request: Request):
    st = store()
    f = await form_dict(request)
    values = _new_values(f)
    title = f.get("title", "").strip()
    try:
        if not title:
            raise PMError("VALIDATION", "A title is required.", details={"field": "title"})
        slug = (f.get("slug") or "").strip() or records.slugify(title, 40)
        body = lifecycle.starting_body(f.get("description", ""), f.get("outline") == "on")
        autonomy = values["autonomy"] if values["autonomy"] in lifecycle.AUTONOMY else "propose"
        p = st.project_new(slug, title, web_actor(), values["module"] or None, values["project_type"] or None, autonomy, body,
                           method=values["method"] or None, group=values["group"] or None)
    except PMError as e:
        trash_link = isinstance(e.details, dict) and bool(e.details.get("trash"))
        return render(request, "project_new.html", status_code=e.http_status, page="projects",
                      **form_context(st, values, field_errors(e), trash_link=trash_link))
    return redirect(f"/project/{p['id']}", "project-created", p["id"])


# ---------- S4a: project page ----------
def _item_filter(items: list[dict], which: str) -> list[dict]:
    keep = {"open": lambda i: i["status"] not in ("done", "dropped"), "ready": lambda i: bool(i.get("ready")),
            "blocked": lambda i: bool(i.get("blocked")), "human": lambda i: bool(i.get("human-required"))}.get(which)
    return [i for i in items if keep(i)] if keep else items


def _project_page(request: Request, slug: str, status_code: int = 200, **extra):
    st = store()
    p = st.project(slug)
    stages = st.registry.stages(p)
    all_items = st.query("item", project=slug)
    which = request.query_params.get("items", "all")
    items = _item_filter(all_items, which)
    groups = [(s, [i for i in items if i["status"] == s]) for s in ITEM_STATUSES]
    ptype = st.registry.get_type(p.get("module"), p.get("project_type"))
    sections, log = spec_sections(p.get("body", ""))
    cur = next((i for i, s in enumerate(stages) if s["id"] == p.get("stage")), -1)
    sample = (p.get("origin") or {}).get("kind") == "sample"
    return render(request, "project.html", status_code=status_code, page="project", p=p, summary=st.project_summary(p), stages=stages,
                  cur=cur, gates=st.gates(slug), groups=groups, ptype=ptype, module=st.registry.modules.get(p.get("module") or ""),
                  total=len(all_items), shown=len(items), item_filter=which, sections=sections, log=log, sample=sample,
                  any_mirrored=any(is_mirrored(i) for i in items), spaces=[i for i in all_items if i.get("space")],
                  twins=TWINS, mirrored=is_mirrored, **extra)


@router.get("/project/unsorted")
def unsorted_page(request: Request):
    """S7: the holding project for tickets with no project. A missing project is an empty state, never an error."""
    st = store()
    p = st.get("pm:project/unsorted")
    items = lifecycle.unsorted_items(st) if p else []
    choices = [x for x in st.query("project") if not x.get("system") and x["status"] != "archived"]
    return render(request, "unsorted.html", page="unsorted", items=items, exists=bool(p), choices=choices, p=p, twins=TWINS,
                  raw=lambda i: ((i.get("x-brain") or {}).get("project_raw") or ""))


@router.post("/project/unsorted/move")
async def unsorted_move(request: Request):
    """Move one ticket (ref + to) or several (repeated `refs`) out of Unsorted; Remember writes an alias rule."""
    st = store()
    form = await request.form()
    refs = [r for r in form.getlist("refs") if r] or ([form.get("ref")] if form.get("ref") else [])
    target, remember = form.get("to", ""), form.get("remember") == "on"
    if not target or not refs:
        raise PMError("VALIDATION", "Choose at least one ticket and a project to move it to.")
    for r in refs:
        lifecycle.move_item(st, r, target, web_actor(), remember=remember)
    return redirect("/project/unsorted", "item-moved" if len(refs) == 1 else "items-moved")


@router.get("/project/{slug}")
def project_page(request: Request, slug: str):
    return _project_page(request, slug)


@router.post("/project/{slug}/item")
async def add_item(request: Request, slug: str):
    f = await form_dict(request)
    title = f.get("title", "").strip()
    if not title:
        raise PMError("VALIDATION", "An item needs a title.")
    fields = {"kind": f.get("kind") or "task", "priority": f.get("priority") or "P2", "body": f.get("body", "")}
    if f.get("estimate_value", "").strip():
        try:
            fields["estimate"] = {"unit": f.get("estimate_unit") or "tokens", "value": float(f["estimate_value"])}
        except ValueError:
            raise PMError("VALIDATION", "An estimate is a number.")
    store().item_new(slug, title, web_actor(), **fields)
    return redirect(f"/project/{slug}", "item-added", slug)


@router.post("/project/{slug}/log")
async def add_note(request: Request, slug: str):
    f = await form_dict(request)
    store().project_log(slug, f.get("text", ""), web_actor())
    return redirect(f"/project/{slug}", "note-added", slug)


# ---------- hide, unhide, archive, restore ----------
@router.post("/project/{slug}/hide")
async def project_hide(request: Request, slug: str):
    f = await form_dict(request)
    lifecycle.hide(store(), slug, web_actor())
    return redirect(safe_path(f.get("next"), f"/project/{slug}"), "project-hidden", slug)


@router.post("/project/{slug}/unhide")
async def project_unhide(request: Request, slug: str):
    f = await form_dict(request)
    lifecycle.unhide(store(), slug, web_actor())
    return redirect(safe_path(f.get("next"), f"/project/{slug}"), "project-unhidden", slug)


@router.get("/project/{slug}/archive")
def archive_confirm(request: Request, slug: str):
    st = store()
    return render(request, "confirm_archive.html", page="project", p=st.project(slug), prev=lifecycle.archive_preview(st, slug), twins=TWINS)


@router.post("/project/{slug}/archive")
async def project_archive(request: Request, slug: str):
    """Archive at once, unless gates are pending and the person has not yet seen the confirmation page."""
    st = store()
    f = await form_dict(request)
    if lifecycle.archive_preview(st, slug)["pending_gates"] and f.get("confirm") != "1":
        return redirect(f"/project/{slug}/archive")
    lifecycle.archive(st, slug, web_actor())
    return redirect(safe_path(f.get("next"), f"/project/{slug}"), "project-archived", slug)


@router.post("/project/{slug}/restore")
async def project_restore(request: Request, slug: str):
    f = await form_dict(request)
    lifecycle.restore(store(), slug, web_actor())
    return redirect(safe_path(f.get("next"), f"/project/{slug}"), "project-restored", slug)


# ---------- trash (single project) ----------
@router.get("/project/{slug}/trash")
def trash_confirm(request: Request, slug: str):
    st = store()
    return render(request, "confirm_trash.html", page="project", p=st.project(slug), prev=lifecycle.trash_preview(st, slug), twins=TWINS,
                  errors={})


@router.post("/project/{slug}/trash")
async def project_trash(request: Request, slug: str):
    st = store()
    f = await form_dict(request)
    try:
        lifecycle.trash_project(st, slug, web_actor(), f.get("confirm"))
    except PMError as e:
        if e.code != "VALIDATION":
            raise
        return render(request, "confirm_trash.html", status_code=422, page="project", p=st.project(slug),
                      prev=lifecycle.trash_preview(st, slug), twins=TWINS, errors=field_errors(e))
    return redirect("/projects", "project-trashed", slug)


# ---------- S8: merge ----------
@router.get("/project/{slug}/merge")
def merge_page(request: Request, slug: str):
    return _merge_page(request, slug, request.query_params.get("into", ""))


def _merge_page(request: Request, slug: str, into: str, status_code: int = 200, error: str | None = None):
    st = store()
    p = st.project(slug)
    targets = [x for x in st.query("project") if x["id"] != slug and not x.get("system")]
    unsorted_ok = slug != "unsorted"
    prev = lifecycle.merge_preview(st, slug, into) if into and (into in {t["id"] for t in targets} or (into == "unsorted" and unsorted_ok)) else None
    return render(request, "merge.html", status_code=status_code, page="project", p=p, targets=targets, into=into, prev=prev,
                  error=error, twins=TWINS)


@router.post("/project/{slug}/merge")
async def merge_apply(request: Request, slug: str):
    f = await form_dict(request)
    into = f.get("into", "")
    if not into:
        return _merge_page(request, slug, "", 422, "Choose the project to merge into.")
    res = lifecycle.merge(store(), slug, into, web_actor())
    return redirect(f"/project/{into}", "project-merged", res["merge_id"])


# ---------- S4b: edit ----------
EDIT_FIELDS = ("title", "group", "status", "module", "project_type", "method", "autonomy", "body")


def _edit_values(p: dict) -> dict:
    return {"title": p["title"], "group": p.get("group") or "", "status": p["status"], "module": p.get("module") or "",
            "project_type": p.get("project_type") or "generic", "method": p.get("method") or "", "autonomy": p.get("autonomy") or "propose",
            "body": p.get("body") or ""}


def _edit_changes(st, p: dict, f: dict) -> dict:
    """Turn submitted form values into a `project_set` change dict (only fields that differ from the record)."""
    cur, new = _edit_values(p), {k: f.get(k, cur_v) for k, cur_v in _edit_values(p).items()}
    if p["status"] == "archived":
        new["status"] = "archived"  # archiving and restoring are their own buttons
    new["body"] = new["body"].replace("\r\n", "\n")
    out = {}
    for k in EDIT_FIELDS:
        if new[k] != cur[k]:
            out[k] = (new[k] or None) if k in ("module", "method", "group") else new[k]
    return out


@router.get("/project/{slug}/edit")
def edit_form(request: Request, slug: str):
    st = store()
    p = st.project(slug)
    values = _edit_values(p)
    for k in EDIT_FIELDS:
        if k in request.query_params:
            values[k] = request.query_params[k]
    ctx = form_context(st, values)
    if "module" in request.query_params and "project_type" not in request.query_params and ctx["types"]:
        values["project_type"] = ctx["types"][0]["id"]
        ctx = form_context(st, values)
    return render(request, "project_edit.html", page="project", p=p, **ctx)


@router.post("/project/{slug}/edit")
async def edit_submit(request: Request, slug: str):
    st = store()
    p = st.project(slug)
    f = await form_dict(request)
    values = {**_edit_values(p), **{k: f[k] for k in EDIT_FIELDS if k in f}}
    try:
        changes = _edit_changes(st, p, f)
        plan = st.project_set(slug, changes, web_actor(), dry_run=True)
        if ("module" in changes or "project_type" in changes) and f.get("confirm") != "1":
            return render(request, "project_edit_preview.html", page="project", p=p, plan=plan, values=values, twins=TWINS,
                          changes=changes, current=st.registry.get_type(p.get("module"), p.get("project_type")))
        if plan["changed"]:
            st.project_set(slug, changes, web_actor())
    except PMError as e:
        return render(request, "project_edit.html", status_code=e.http_status, page="project", p=p,
                      **form_context(st, values, field_errors(e)))
    return redirect(f"/project/{slug}", "project-updated", slug)


# ---------- S2b, S2c: cleanup ----------
def _cleanup_rows(st) -> list[dict]:
    rows = []
    for p in st.query("project"):
        if p.get("system"):
            continue
        rows.append({**lifecycle.project_facts(st, p), "status": p["status"], "hidden": bool(p.get("hidden"))})
    return sorted(rows, key=lambda r: r["title"].lower())


@router.get("/projects/cleanup")
def cleanup_page(request: Request):
    st = store()
    flag = request.query_params.get("flag", "")
    rows = _cleanup_rows(st)
    all_flags = sorted({f for r in rows for f in r["flags"]})
    imported = [r for r in rows if r["origin"]["kind"] in ("import", "sample", "merge")]
    shown = [r for r in rows if not flag or flag in r["flags"]]
    select_flag = request.query_params.get("select", "")
    return render(request, "cleanup.html", page="projects", rows=shown, all_flags=all_flags, flag=flag, has_imported=bool(imported),
                  select_flag=select_flag, targets=[r for r in rows if r["status"] != "archived"], twins=TWINS)


def _confirm_context(st, action: str, slugs: list[str], into: str, errors: dict | None = None) -> dict:
    rows, missing = [], []
    for s in slugs:
        try:
            p = st.project(s)
            row = {**lifecycle.project_facts(st, p), "needs_typed_slug": False}
            if action == "trash":
                row["needs_typed_slug"] = row["pm_owned_items"] > 0
            if action == "archive":
                row["pending"] = row["pending_gates"]
            rows.append(row)
        except PMError:
            missing.append(s)
    return {"action": action, "label": BULK_LABEL.get(action, action), "rows": rows, "missing": missing, "into": into, "errors": errors or {}}


@router.get("/projects/cleanup/confirm")
def cleanup_confirm(request: Request):
    action = request.query_params.get("action", "")
    if action not in BULK_LABEL:
        raise PMError("USAGE", "Choose Hide, Archive, Merge into or Trash.")
    slugs = slugs_from(request)
    if not slugs:
        raise PMError("VALIDATION", "Select at least one project first.", "Go back to Cleanup and tick the projects.")
    into = request.query_params.get("into", "")
    if action == "merge" and not into:
        raise PMError("VALIDATION", "Choose the project to merge into.")
    return render(request, "confirm_bulk.html", page="projects", twins=TWINS, **_confirm_context(store(), action, slugs, into))


@router.post("/projects/cleanup/apply")
async def cleanup_apply(request: Request):
    """Run one operation per selected project and show 'N done, M skipped' with the reasons on this response."""
    st = store()
    form = await request.form()
    action = form.get("action", "")
    slugs = list(dict.fromkeys(form.getlist("slugs")))
    into = form.get("into", "")
    confirms = {k[len("confirm__"):]: v for k, v in form.items() if k.startswith("confirm__") and isinstance(v, str)}
    if action == "trash":  # the typed slug is checked here on the server, before anything is trashed
        bad = {}
        for s in slugs:
            try:
                p = st.project(s)
            except PMError:
                continue
            if lifecycle.project_facts(st, p)["pm_owned_items"] and confirms.get(s, "").strip() != s:
                bad[s] = f"Type {s} to confirm."
        if bad:
            return render(request, "confirm_bulk.html", status_code=422, page="projects", twins=TWINS,
                          **_confirm_context(st, action, slugs, into, bad))
    result = lifecycle.bulk(st, action, slugs, web_actor(), into=into, confirms=confirms)
    return render(request, "bulk_result.html", page="projects", result=result, label=BULK_LABEL.get(action, action), into=into, twins=TWINS)


# ---------- S9: trash ----------
@router.get("/trash")
def trash_page(request: Request):
    st = store()
    entries = lifecycle.trash_entries(st)
    for e in entries:
        e["conflicts"] = lifecycle.restore_conflicts(st, e) if e.get("reason") != "merge" else []
    return render(request, "trash.html", page="trash", entries=entries, twins=TWINS)


@router.post("/trash/{entry}/restore")
def trash_restore(entry: str):
    p = lifecycle.trash_restore(store(), entry, web_actor())
    return redirect(f"/project/{p['id']}", "project-untrashed", p["id"])


@router.post("/trash/merges/{merge_id}/undo")
def merge_undo(merge_id: str):
    res = lifecycle.merge_undo(store(), merge_id, web_actor())
    return redirect(f"/project/{res['project']}", "merge-undone", res["project"])

