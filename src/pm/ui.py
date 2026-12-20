"""Server-rendered web UI. Web sessions are class 'human': the gate in front of the app
(network and login) is what authenticates them. Every action here has a CLI and API twin."""

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import __version__, importing, interchange, lifecycle
from .api import store
from .errors import PMError
from .hardening import web_actor
from .store import ITEM_STATUSES, is_counted, is_mirrored, read_only_message

WEB = Path(__file__).parent / "web"
templates = Jinja2Templates(directory=str(WEB / "templates"))
router = APIRouter()
STATUS_LABEL = {"backlog": "Backlog", "needs-input": "Needs input", "in-progress": "In progress", "review": "Review",
                "done": "Done", "dropped": "Dropped"}


# Fixed notice copy. A redirect carries only a code and a reference, never free text (screens section 0), so the
# page looks the code up here and an unknown code shows nothing. Each entry may name an Undo (label, POST path).
NOTICES = {
    "project-created": ("Project created.", None),
    "project-updated": ("Project saved.", None),
    "project-hidden": ("Project hidden. Its data and items are unchanged.", "/project/{ref}/unhide"),
    "project-unhidden": ("Project shown again.", "/project/{ref}/hide"),
    "project-archived": ("Project archived. Pending gates stay pending.", "/project/{ref}/restore"),
    "project-restored": ("Project restored.", None),
    "project-trashed": ("Project moved to the trash. The tickets in the source system are not changed.", "/trash/{ref}/restore"),
    "project-untrashed": ("Project restored from the trash.", None),
    "project-merged": ("Projects merged. The tickets in the source system are not changed.", "/trash/merges/{ref}/undo"),
    "merge-undone": ("Merge undone. The earlier project and its items are back.", None),
    "note-added": ("Note added.", None),
    "item-added": ("Item added. It is not ready until a human decides.", None),
    "item-moved": ("Item moved.", None),
    "items-moved": ("Items moved.", None),
}
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_-]{0,79}$")


def safe_path(path: str | None, fallback: str) -> str:
    """Accept only a local path: one leading slash, not two, no backslash or control character (open-redirect guard)."""
    if path and path.startswith("/") and not path.startswith("//") and not re.search(r"[\\\x00-\x1f]", path):
        return path
    return fallback


def redirect(path: str, done: str | None = None, ref: str | None = None, fallback: str = "/") -> RedirectResponse:
    """Post, redirect, get: 303 to a validated local path, adding ?done=<code>&ref=<ref> when a notice follows."""
    target = safe_path(path, fallback)
    if done:
        q = {"done": done, **({"ref": ref} if ref else {})}
        target += ("&" if "?" in target else "?") + urlencode(q)
    return RedirectResponse(target, status_code=303)


def notice_for(request: Request) -> dict | None:
    """Build the notice from ?done= and ?ref= if the code is known and the reference looks like a slug or id."""
    code, ref = request.query_params.get("done", ""), request.query_params.get("ref", "")
    if code not in NOTICES:
        return None
    ref = ref if _REF.match(ref) else ""
    text, undo = NOTICES[code]
    if undo and not ref:
        undo = None
    return {"text": text, "ref": ref, "undo": undo.format(ref=quote(ref, safe=":")) if undo else None}


@dataclass(frozen=True)
class Header:
    """View model for the header annunciator. Templates read attributes of this object, never keys of a
    dict, so a field can never collide with a dict method such as items (a dataclass is plain attribute access)."""

    projects: int
    open_items: int
    pending_gates: int
    autonomy: str
    storage_ok: bool
    hidden: int = 0
    unsorted: int = 0
    modules: list = field(default_factory=list)


def build_header(st, autonomy: str | None = None) -> Header:
    """Summarise the store for the header: counts follow the project-state rules (hidden, archived, finished and
    system projects are not counted), and `hidden` is how many are set aside."""
    s = st.status()
    chk = s["storage"]
    return Header(projects=s["counted_projects"], open_items=s["open_items"], pending_gates=s["counted_pending_gates"],
                  autonomy=autonomy or "per project", storage_ok=bool(chk["sentinel"] and chk["separate_filesystem"]),
                  hidden=s["hidden_projects"], unsorted=len(lifecycle.unsorted_items(st)), modules=list(s["modules"]))


def render(request: Request, name: str, status_code: int = 200, **ctx):
    st = store()
    p = ctx.get("p")
    base = {"version": __version__, "here": request.url.path,  # the page's own path, for forms to return to; the query string is never echoed
            "header": build_header(st, p.get("autonomy") if isinstance(p, dict) else None),
            "statuses": ITEM_STATUSES, "status_label": STATUS_LABEL, "notice": notice_for(request)}
    return templates.TemplateResponse(request, name, {**base, **ctx}, status_code=status_code)


def back(next_path: str | None, fallback: str = "/"):
    """Redirect after a form post to the `next` path the page put in the form, validated as a local path, else the fallback.
    The Referer header is never used: a cross-site post could otherwise steer the redirect (draft review BUG-9)."""
    return RedirectResponse(safe_path(next_path, safe_path(fallback, "/")), status_code=303)


@router.get("/healthz")
def healthz():
    st = store()
    st.guard()
    return {"ok": True, "version": __version__}


def group_rows(rows: list[dict]) -> list[tuple[str | None, list[dict]]]:
    """Group project rows by their `group` label (ungrouped last) when more than one group exists; else one list."""
    names = sorted({r.get("group") for r in rows if r.get("group")}, key=str.lower)
    if len(names) + (1 if any(not r.get("group") for r in rows) else 0) <= 1:
        return [(None, rows)]
    return [(n, [r for r in rows if r.get("group") == n]) for n in names] + \
        ([(None, [r for r in rows if not r.get("group")])] if any(not r.get("group") for r in rows) else [])


@router.get("/")
def dashboard(request: Request):
    """The Bridge: what needs a human, and where each project stands. Only counted projects feed Awaiting you
    and Needs a human look; the rest are summarised in one quiet line (lifecycle section 2)."""
    st = store()
    show = request.query_params.get("show", "active")
    show = show if show in lifecycle.SHOW_FILTERS else "active"
    projects = lifecycle.project_rows(st, show)
    counted = {p["id"] for p in st.query("project") if is_counted(p)}
    gates = [g for g in st.gates(None, "pending") if g.get("project") in counted]
    waiting = [i for i in st.query("item") if i["project"] in counted and i["status"] not in ("done", "dropped")
               and (i["status"] in ("review", "needs-input") or i.get("human-required"))]
    waiting.sort(key=lambda i: i.get("updated") or "", reverse=True)
    for g in gates:
        g["evidence_count"] = len(g.get("evidence") or [])
    finished = lifecycle.project_rows(st, "finished") if show == "active" else []
    return render(request, "dashboard.html", page="dashboard", projects=projects, groups=group_rows(projects), gates=gates,
                  waiting=waiting[:15], waiting_total=len(waiting), quiet=lifecycle.waiting_in_quiet_projects(st),
                  unsorted_count=len(lifecycle.unsorted_items(st)), finished=finished, show=show, filters=lifecycle.SHOW_FILTERS,
                  any_projects=any(not p.get("system") for p in st.query("project")))


@router.post("/project/{slug}/stage")
def stage_next(slug: str, next: str = Form("")):
    store().stage_next(slug, web_actor())
    return back(next, f"/project/{slug}")


@router.post("/item/set")
def item_set(ref: str = Form(...), field: str = Form(...), value: str = Form(...), next: str = Form("")):
    if field not in ("ready", "status", "blocked", "human-required", "priority"):
        raise PMError("USAGE", f"The web form cannot set {field}.")
    v = {"true": True, "false": False}.get(value, value)
    item = store().find_item(ref)
    if is_mirrored(item) and field in ("status", "ready"):
        # Mirrored tickets are owned by their source while the mirror is read-only (lifecycle section 5, draft review BUG-3).
        raise PMError("READ_ONLY", *read_only_message(item))
    store().item_set(ref, {field: v}, web_actor())
    return back(next, f"/project/{item['project']}")


@router.post("/gate/{gate_id}/{decision}")
def gate_decide(gate_id: str, decision: str, next: str = Form("")):
    if decision not in ("approve", "reject"):
        raise PMError("USAGE", "A gate can be approved or rejected.")
    g = store().gate_decide(gate_id, decision == "approve", web_actor())
    return back(next, f"/project/{g['project']}")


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
        pl = importing.build_bundle_plan(st, header, recs)
        applied = interchange.apply(st, pl, web_actor(), header.get("id", "pasted")) if action == "apply" else None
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
    api = []  # built from the OpenAPI document, which lists every route even when routers are nested
    for path, ops in request.app.openapi()["paths"].items():
        if path.startswith("/api/v1"):
            api.append((", ".join(sorted(m.upper() for m in ops)), path))
    from .cli import EXIT_CODES
    return render(request, "reference.html", page="reference", api=sorted(api, key=lambda x: x[1]), cli=_cli_rows(), exits=EXIT_CODES)
