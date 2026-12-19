"""JSON HTTP API under /api/v1. Callers are class 'agent': human-only actions are refused (exit 4 / HTTP 403).
Humans act through the web UI. Bodies use the same field names as the interchange records."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import __version__, interchange, lifecycle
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
def gate_approve(gate_id: str, request: Request):
    return ok(store().gate_decide(gate_id, True, actor_of(request)))


@router.post("/gates/{gate_id}/reject")
def gate_reject(gate_id: str, request: Request):
    return ok(store().gate_decide(gate_id, False, actor_of(request)))


@router.post("/import")
async def import_(request: Request, dry_run: bool = True, apply: bool = False):
    header, recs = interchange.read_bundle(text=(await request.body()).decode("utf-8"))
    pl = interchange.plan(store(), recs, header)
    applied = None
    if apply:
        applied = interchange.apply(store(), pl, actor_of(request), header.get("id", "adhoc"))  # refused for agents
    return ok({"counts": pl["counts"], "operations": pl["operations"], "errors": pl["errors"], "applied": applied})


@router.get("/export")
def export(project: str, format: str = "jsonl"):
    header, recs = interchange.export_project(store(), project)
    if format == "json":
        return ok({"header": header, "records": recs})
    return PlainTextResponse(interchange.to_jsonl(header, recs), media_type="application/x-ndjson")


@router.get("/schema/{name}")
def schema(name: str):
    if name not in interchange.schema_names():
        raise PMError("NOT_FOUND", f"No schema {name}.", "Known: " + ", ".join(interchange.schema_names()))
    return interchange.schema(name)


@router.get("/events")
def events(limit: int = 50):
    return ok(store().events(limit))
