"""JSON HTTP API under /api/v1. Callers are class 'agent': human-only actions are refused (exit 4 / HTTP 403).
Humans act through the web UI. Bodies use the same field names as the interchange records."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import __version__, importing, interchange, lifecycle, rules, sample
from .errors import Actor, PMError
from .store import Store

router = APIRouter(prefix="/api/v1")
_store: Store | None = None


def store() -> Store:
    global _store
    if _store is None:
        _store = Store()
    return _store


def reset_store() -> None:
    global _store
    _store = None


def actor_of(request: Request) -> Actor:
    return Actor(request.headers.get("x-pm-actor", "api-agent")[:40], "agent", "api")


async def json_body(request: Request) -> dict:
    """Read an optional JSON object body: an empty body is an empty dict, anything else must be an object."""
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        b = await request.json()
    except ValueError:
        raise PMError("USAGE", "The request body is not valid JSON.")
    if not isinstance(b, dict):
        raise PMError("USAGE", "The request body must be a JSON object.")
    return b


def ok(data, **extra):
    return {"ok": True, "data": data, "warnings": [], **extra}


@router.get("/healthz")
def healthz():
    st = store()
    try:
        st.guard()
        return {"ok": True, "version": __version__, "storage": st.storage_check(), "modules": list(st.registry.modules)}
    except PMError as e:
        return JSONResponse(e.to_dict(), status_code=e.http_status)


@router.post("/reindex")
def reindex():
    """Rebuild the index from the files and list the files that could not be read. The index is a cache, so any caller may."""
    return ok(store().reindex_report())


@router.get("/mode")
def get_mode():
    return ok({"mode": store().mode()})


@router.put("/mode")
async def put_mode(request: Request):
    b = await json_body(request)
    st = store()
    st.set_mode(str(b.get("mode", "")), actor_of(request))
    return ok({"mode": st.mode()})


@router.get("/status")
def status():
    return ok(store().status())


@router.get("/modules")
def modules():
    return ok({"modules": store().registry.summary(), "errors": store().registry.errors,
               "project_types": store().registry.project_types()})


@router.get("/projects")
def projects(show: str = "all", q: str = "", sort: str = "title"):
    return ok(lifecycle.project_rows(store(), show, q, sort, include_system=True))


@router.get("/projects/{slug}")
def project(slug: str):
    st = store()
    p = st.project(slug)
    return ok({**st.project_summary(p), "stages": st.registry.stages(p), "gates": st.gates(slug), "body": p.get("body", "")})


@router.post("/projects")
async def project_new(request: Request):
    b = await request.json()
    if not b.get("slug") and not b.get("title"):
        raise PMError("USAGE", "A project needs a slug or a title.")
    body = lifecycle.starting_body(b.get("body", ""), bool(b.get("outline"))) if b.get("outline") else b.get("body", "")
    p = store().project_new(b.get("slug") or b["title"], b.get("title") or b["slug"], actor_of(request), b.get("module"),
                            b.get("project_type"), b.get("autonomy", "propose"), body, method=b.get("method"), group=b.get("group"))
    return ok(p)


@router.patch("/projects/{slug}")
async def project_set(slug: str, request: Request, dry_run: bool = False):
    return ok(store().project_set(slug, await request.json(), actor_of(request), dry_run=dry_run))


@router.post("/projects/{slug}/hide")
def project_hide(slug: str, request: Request):
    return ok(lifecycle.hide(store(), slug, actor_of(request)))


@router.post("/projects/{slug}/unhide")
def project_unhide(slug: str, request: Request):
    return ok(lifecycle.unhide(store(), slug, actor_of(request)))


@router.post("/projects/{slug}/archive")
async def project_archive(slug: str, request: Request):
    b = await json_body(request)
    return ok(lifecycle.archive(store(), slug, actor_of(request), dry_run=bool(b.get("dry_run"))))


@router.post("/projects/{slug}/restore")
def project_restore(slug: str, request: Request):
    return ok(lifecycle.restore(store(), slug, actor_of(request)))


@router.post("/projects/{slug}/trash")
async def project_trash(slug: str, request: Request):
    b = await json_body(request)
    return ok(lifecycle.trash_project(store(), slug, actor_of(request), b.get("confirm"), bool(b.get("dry_run"))))


@router.post("/projects/{slug}/merge")
async def project_merge(slug: str, request: Request):
    b = await json_body(request)
    if not b.get("into"):
        raise PMError("USAGE", "A merge needs a target: {\"into\": \"<slug>\"}.")
    return ok(lifecycle.merge(store(), slug, str(b["into"]), actor_of(request), bool(b.get("dry_run"))))


@router.post("/merges/{merge_id}/undo")
async def merge_undo(merge_id: str, request: Request):
    b = await json_body(request)
    return ok(lifecycle.merge_undo(store(), merge_id, actor_of(request), bool(b.get("force")), bool(b.get("dry_run"))))


@router.post("/projects/{slug}/log")
async def project_log(slug: str, request: Request):
    b = await json_body(request)
    return ok(store().project_log(slug, str(b.get("text", "")), actor_of(request)))


@router.get("/trash")
def trash():
    return ok(lifecycle.trash_entries(store()))


@router.post("/trash/{entry}/restore")
async def trash_restore(entry: str, request: Request):
    b = await json_body(request)
    return ok(lifecycle.trash_restore(store(), entry, actor_of(request), bool(b.get("dry_run"))))


@router.post("/projects/{slug}/stage/next")
def stage_next(slug: str, request: Request):
    return ok(store().stage_next(slug, actor_of(request)))


@router.get("/items")
def items(project: str | None = None, status: str | None = None, ready: bool | None = None, include_archived: bool = False):
    return ok(store().items(project, status, ready, include_archived))


@router.post("/items")
async def item_new(request: Request):
    b = await request.json()
    for req in ("project", "title"):
        if not b.get(req):
            raise PMError("USAGE", f"An item needs {req}.")
    if b.get("ready"):
        actor_of(request).require_human("Setting ready=true", "Items are created with ready:false; a human sets ready in the web UI.")
    fields = {k: v for k, v in b.items() if k not in ("project", "title", "ready", "type", "id", "ref")}
    return ok(store().item_new(b["project"], b["title"], actor_of(request), **fields))


@router.post("/items/{key:path}/log")
async def item_log(key: str, request: Request):
    b = await request.json()
    return ok(store().item_log(key, str(b.get("text", "")), actor_of(request)))


@router.post("/items/{key:path}/claim")
def item_claim(key: str, request: Request):
    return ok(store().item_claim(key, actor_of(request)))


@router.get("/items/{key:path}")
def item(key: str):
    return ok(store().find_item(key))


@router.patch("/items/{key:path}")
async def item_set(key: str, request: Request):
    return ok(store().item_set(key, await request.json(), actor_of(request)))


@router.get("/gates")
def gates(project: str | None = None, status: str | None = None):
    return ok(store().gates(project, status))


@router.post("/gates")
async def gate_request(request: Request):
    b = await request.json()
    return ok(store().gate_request(b["project"], b["title"], actor_of(request), b.get("stage"), b.get("evidence")))


@router.post("/gates/{gate_id}/approve")
async def gate_approve(gate_id: str, request: Request):
    return ok(store().gate_decide(gate_id, True, actor_of(request), (await json_body(request)).get("reason")))


@router.post("/gates/{gate_id}/reject")
async def gate_reject(gate_id: str, request: Request):
    return ok(store().gate_decide(gate_id, False, actor_of(request), (await json_body(request)).get("reason")))


@router.get("/questions")
def questions(status: str | None = None):
    return ok(store().questions(status))


@router.post("/questions")
async def question_add(request: Request):
    b = await json_body(request)
    return ok(store().question_new(b.get("title", ""), actor_of(request), b.get("project"), b.get("body", ""), b.get("about")))


@router.post("/questions/{qid}/answer")
async def question_answer(qid: str, request: Request):
    return ok(store().question_answer(qid, (await json_body(request)).get("answer", ""), actor_of(request)))


def _plan_view(pl: dict) -> dict:
    keys = ("counts", "operations", "errors", "source", "projects_found", "skipped_files", "warnings", "blocking", "tombstoned",
            "kept_local", "legacy_projects", "rules_error", "dry_run_only", "conflicts")
    return {k: pl.get(k) for k in keys}


@router.post("/import")
async def import_(request: Request, dry_run: bool = True, apply: bool = False, stage: bool = False, allow_new_projects: bool = False,
                  on_conflict: str | None = None):
    """Check a bundle (the default), stage the plan for review (?stage=true), or apply it (?apply=true, human only)."""
    header, recs = interchange.read_bundle(text=(await request.body()).decode("utf-8"))
    if on_conflict not in (None, "skip", "newer"):
        raise PMError("USAGE", "on_conflict is skip or newer.")
    rejected = interchange.quarantine(store(), header, recs, header.get("id") or "bundle")
    pl = importing.build_bundle_plan(store(), header, recs, interactive=stage, allow_new=allow_new_projects, on_conflict=on_conflict or "report")
    out = _plan_view(pl)
    out["applied"] = None
    out["rejected"] = rejected
    if pl.get("unresolved_conflicts") and not apply:
        raise PMError("CONFLICT", f"{pl['unresolved_conflicts']} record(s) are older than what is stored.",
                      "Repeat with ?on_conflict=skip or ?on_conflict=newer.", details={"conflicts": pl["conflicts"][:20]})
    if stage:
        if pl["errors"] or pl.get("dry_run_only"):
            raise PMError("VALIDATION", "Nothing staged: the check found problems.", details=pl["errors"][:20] or pl.get("rules_error"))
        doc = importing.stage(store(), pl, actor_of(request))
        out.update(plan_id=doc["id"], review_url=f"/import/plans/{doc['id']}", expires=doc["expires"])
    if apply:
        out["applied"] = interchange.apply(store(), pl, actor_of(request), header.get("id", "adhoc"))  # refused for agents
    return ok(out)


@router.post("/inbox/scan")
def inbox_scan(request: Request):
    """Check the file-drop inbox: refused files move to rejected with a note. Nothing is applied."""
    return ok(interchange.scan_inbox(store(), actor_of(request)))


@router.get("/import/history")
def import_history():
    return ok(importing.history(store()))


@router.get("/import/plans/{plan_id}")
def import_plan(plan_id: str):
    doc = importing.load_plan(store(), plan_id)
    pl = importing.replan(store(), doc) if doc["state"] == "pending" and not doc["expired"] else {}
    return ok({"id": doc["id"], "state": doc["state"], "expired": doc["expired"], "expires": doc["expires"], "choices": doc["choices"],
               "plan": _plan_view(pl) if pl else None})


@router.post("/import/plans/{plan_id}/apply")
def import_plan_apply(plan_id: str, request: Request):
    """Apply a staged plan. Agents are refused (403); the web review page is the usual way."""
    return ok(importing.apply_plan(store(), plan_id, actor_of(request)))


@router.post("/import/plans/{plan_id}/choices")
async def import_plan_choices(plan_id: str, request: Request):
    """Save review choices with a staged plan: {"choices": {"<normalised raw string>": {"action": "unsorted"}}}. They become
    rules only when a human applies the plan. Actions: existing (slug), create (slug, title, group), unsorted, ignore."""
    b = await json_body(request)
    ch = b.get("choices")
    if not isinstance(ch, dict) or not all(isinstance(v, dict) and v.get("action") in ("existing", "create", "unsorted", "ignore") for v in ch.values()):
        raise PMError("USAGE", "choices must map each raw string to an object with an action.")
    return ok(importing.save_choices(store(), plan_id, ch)["choices"])


@router.post("/import/plans/{plan_id}/discard")
def import_plan_discard(plan_id: str, request: Request):
    importing.discard(store(), plan_id, actor_of(request))
    return ok({"plan_id": plan_id, "state": "discarded"})


@router.get("/rules")
def rules_show(source: str = "brain"):
    doc, err = rules.load_safe(store())
    return ok({"rules_error": err, "source": source, **{k: v for k, v in rules.source_config(doc, source).items() if k != "projects"},
               "projects": doc["projects"], "tombstones": doc["tombstones"]})


@router.get("/rules/explain")
def rules_explain(raw: str, source: str = "brain"):
    return ok(rules.explain(store(), raw, source))


@router.post("/rules")
async def rules_update(request: Request):
    """Change one rule: {"op": "alias", "raw", "slug"} | {"op": "ignore", "raw"} | {"op": "remove", "kind", "value"}. Human only."""
    b = await json_body(request)
    st, actor, src = store(), actor_of(request), str(b.get("source") or "brain")
    op = b.get("op")
    if op == "alias":
        return ok(rules.set_alias(st, actor, str(b.get("raw", "")), str(b.get("slug", "")), src))
    if op == "ignore":
        return ok(rules.set_ignore(st, actor, str(b.get("raw", "")), src))
    if op == "remove":
        return ok(rules.remove_rule(st, actor, str(b.get("kind", "")), str(b.get("value", "")), src))
    raise PMError("USAGE", "op must be alias, ignore or remove.")


@router.get("/sample")
def sample_status():
    return ok(sample.status(store()))


@router.post("/sample/load")
def sample_load(request: Request):
    return ok(sample.load(store(), actor_of(request)))


@router.post("/sample/remove")
def sample_remove(request: Request):
    return ok(sample.remove(store(), actor_of(request)))


@router.get("/export")
def export(project: str, format: str = "jsonl"):
    header, recs = interchange.export_project(store(), project)
    if format == "json":
        return ok({"header": header, "records": recs})
    return PlainTextResponse(interchange.to_jsonl(header, recs), media_type="application/x-ndjson")


@router.get("/example/{rtype}")
def example(rtype: str):
    """A valid example record of a type (the twin of `pm example`)."""
    if rtype not in interchange.example_types():
        raise PMError("NOT_FOUND", f"No example for {rtype}.", "Known: " + ", ".join(interchange.example_types()))
    return ok(interchange.example(rtype))


@router.get("/schema/{name}")
def schema(name: str):
    if name not in interchange.schema_names():
        raise PMError("NOT_FOUND", f"No schema {name}.", "Known: " + ", ".join(interchange.schema_names()))
    return interchange.schema(name)


@router.get("/events")
def events(limit: int = 50):
    return ok(store().events(limit))
