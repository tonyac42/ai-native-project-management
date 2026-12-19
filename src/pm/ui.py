"""Server-rendered web UI. Web sessions are class 'human': the gate in front of the app
(network and login) is what authenticates them. Every action here has a CLI and API twin."""

from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import __version__, interchange
from .api import store
from .errors import Actor, PMError
from .store import ITEM_STATUSES

WEB = Path(__file__).parent / "web"
templates = Jinja2Templates(directory=str(WEB / "templates"))
router = APIRouter()
HUMAN = Actor("human", "human", "web")
STATUS_LABEL = {"backlog": "Backlog", "needs-input": "Needs input", "in-progress": "In progress", "review": "Review",
                "done": "Done", "dropped": "Dropped"}


@dataclass(frozen=True)
class Header:
    """View model for the header annunciator. Templates read attributes of this object, never keys of a
    dict, so a field can never collide with a dict method such as items (a dataclass is plain attribute access)."""

    projects: int
    open_items: int
    pending_gates: int
    autonomy: str
    storage_ok: bool
    modules: list = field(default_factory=list)


def build_header(st, autonomy: str | None = None) -> Header:
    """Summarise the store for the header (aggregation over the status dict, subscript access only)."""
    s = st.status()
    open_items = sum(n for state, n in s["items_by_status"].items() if state not in ("done", "dropped"))
    chk = s["storage"]
    return Header(projects=s["projects"], open_items=open_items, pending_gates=s["pending_gates"],
                  autonomy=autonomy or "per project", storage_ok=bool(chk["sentinel"] and chk["separate_filesystem"]),
                  modules=list(s["modules"]))


def render(request: Request, name: str, **ctx):
    st = store()
    p = ctx.get("p")
    base = {"version": __version__, "header": build_header(st, p.get("autonomy") if isinstance(p, dict) else None),
            "statuses": ITEM_STATUSES, "status_label": STATUS_LABEL}
    return templates.TemplateResponse(request, name, {**base, **ctx})


def back(request: Request, fallback: str = "/"):
    return RedirectResponse(request.headers.get("referer") or fallback, status_code=303)


@router.get("/healthz")
def healthz():
    st = store()
    st.guard()
    return {"ok": True, "version": __version__}


@router.get("/")
def dashboard(request: Request):
    st = store()
    projects = [st.project_summary(p) for p in st.query("project")]
    for p in projects:
        stages = {s["id"]: s for s in st.registry.stages(p)}
        p["stage_title"] = stages.get(p.get("stage"), {}).get("title", p.get("stage") or "none")
        p["module_title"] = st.registry.modules.get(p.get("module") or "", {}).get("title")
    gates = st.gates(None, "pending")
    waiting = [i for i in st.query("item") if i["status"] in ("review", "needs-input") or i.get("human-required")]
    waiting = [i for i in waiting if i["status"] not in ("done", "dropped")]
    return render(request, "dashboard.html", page="dashboard", projects=projects, gates=gates, waiting=waiting[:15],
                  waiting_total=len(waiting))


@router.get("/project/{slug}")
def project(request: Request, slug: str):
    st = store()
    p = st.project(slug)
    stages = st.registry.stages(p)
    items = st.query("item", project=slug)
    groups = [(s, [i for i in items if i["status"] == s]) for s in ITEM_STATUSES]
    ptype = st.registry.get_type(p.get("module"), p.get("project_type"))
    mod = st.registry.modules.get(p.get("module") or "")
    cur = next((i for i, s in enumerate(stages) if s["id"] == p.get("stage")), -1)
    return render(request, "project.html", page="project", p=p, summary=st.project_summary(p), stages=stages, cur=cur,
                  gates=st.gates(slug), groups=groups, ptype=ptype, module=mod, total=len(items))


@router.post("/project/{slug}/stage")
def stage_next(request: Request, slug: str):
    store().stage_next(slug, HUMAN)
    return back(request, f"/project/{slug}")


@router.post("/project/{slug}/item")
def add_item(request: Request, slug: str, title: str = Form(...), kind: str = Form("task"), priority: str = Form("P2")):
    store().item_new(slug, title.strip(), HUMAN, kind=kind, priority=priority)
    return back(request, f"/project/{slug}")


@router.post("/item/set")
def item_set(request: Request, ref: str = Form(...), field: str = Form(...), value: str = Form(...)):
    if field not in ("ready", "status", "blocked", "human-required", "priority"):
        raise PMError("USAGE", f"The web form cannot set {field}.")
    v = {"true": True, "false": False}.get(value, value)
    store().item_set(ref, {field: v}, HUMAN)
    return back(request)


@router.post("/gate/{gate_id}/{decision}")
def gate_decide(request: Request, gate_id: str, decision: str):
    if decision not in ("approve", "reject"):
        raise PMError("USAGE", "A gate can be approved or rejected.")
    store().gate_decide(gate_id, decision == "approve", HUMAN)
    return back(request)


@router.get("/interchange")
def interchange_page(request: Request, result=None):
    st = store()
    return render(request, "interchange.html", page="interchange", projects=[p["id"] for p in st.query("project")],
                  schemas=interchange.schema_names(), types=interchange.TYPES, result=result, text="")


@router.post("/interchange")
def interchange_run(request: Request, bundle: str = Form(""), action: str = Form("dry-run")):
    st = store()
    result, err = None, None
    try:
        header, recs = interchange.read_bundle(text=bundle)
        pl = interchange.plan(st, recs, header)
        applied = interchange.apply(st, pl, HUMAN, header.get("id", "pasted")) if action == "apply" else None
        result = {"counts": pl["counts"], "operations": pl["operations"], "errors": pl["errors"], "applied": applied,
                  "applied_mode": action == "apply"}
    except PMError as e:
        err = e.message + (" " + e.hint if e.hint else "")
    return render(request, "interchange.html", page="interchange", projects=[p["id"] for p in st.query("project")],
                  schemas=interchange.schema_names(), types=interchange.TYPES, result=result, error=err, text=bundle)


@router.get("/export/{slug}.jsonl")
def export_download(slug: str):
    header, recs = interchange.export_project(store(), slug)
    return PlainTextResponse(interchange.to_jsonl(header, recs), media_type="application/x-ndjson",
                             headers={"Content-Disposition": f'attachment; filename="{slug}.pm-bundle.jsonl"'})


def _cli_rows() -> list[tuple[str, str]]:
    import argparse

    from .cli import build_parser

    rows: list[tuple[str, str]] = []

    def walk(parser, prefix):
        for act in parser._actions:
            if isinstance(act, argparse._SubParsersAction):
                helps = {a.dest: a.help for a in act._choices_actions}
                for name, sp in act.choices.items():
                    sub_has = any(isinstance(x, argparse._SubParsersAction) for x in sp._actions)
                    if sub_has:
                        walk(sp, f"{prefix} {name}")
                    else:
                        rows.append((f"pm {prefix} {name}".replace("  ", " "), helps.get(name) or ""))

    walk(build_parser(), "")
    return rows


@router.get("/reference")
def reference(request: Request):
    api = []
    for r in request.app.routes:
        path = getattr(r, "path", "")
        if path.startswith("/api/v1"):
            api.append((", ".join(sorted(m for m in r.methods if m not in ("HEAD", "OPTIONS"))), path))
    from .cli import EXIT_CODES
    return render(request, "reference.html", page="reference", api=sorted(api, key=lambda x: x[1]), cli=_cli_rows(), exits=EXIT_CODES)
