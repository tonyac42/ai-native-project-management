"""Web screens for importing (S6): the Import page, the review of a staged plan, and the history of applied imports.

The page only ever checks (a dry run). Applying happens on the review page, by a human, after the project-name decisions
are made. The same plan can be staged by `pm import ... --stage` and opened here by its URL.
"""

from fastapi import APIRouter, Request

from . import importing, interchange
from .errors import PMError
from .hardening import web_actor
from .ui import redirect, render, store

router = APIRouter()
MAX_UPLOAD = 5 * 1024 * 1024
IMPORT_TWINS = {
    "check": "pm import <path> [--profile brain] --stage",
    "apply": "pm import --plan <plan-id> --apply --as-human --yes",
    "folder": "scripts/populate-from-folder.sh <tickets-dir> --stage",
    "history": "pm import --plans",
}
STATUS_HELP = {
    "existing": "A project with this name exists.", "alias": "A rule or a choice maps it.", "new": "A plain name with no project yet.",
    "messy": "Not a plain name. Needs a decision.", "placeholder": "Not a project name. Goes to Unsorted.",
    "ignored": "Ignored. Its tickets are not imported.", "tombstoned": "Removed on purpose. Not imported.",
}


def choice_value(ch: dict | None) -> str:
    """The value a saved choice has in the review form's select (the inverse of importing.parse_choices)."""
    if not ch:
        return ""
    return ch["action"] if ch["action"] in ("unsorted", "ignore") else f"{ch['action']}:{ch.get('slug', '')}"


async def read_input(request: Request) -> tuple[str, str]:
    """The pasted text or the uploaded file (up to 5 MB, decoded as UTF-8) and the import mode from the form."""
    form = await request.form()
    text = str(form.get("bundle") or "")
    up = form.get("bundle_file")
    if up is not None and hasattr(up, "read"):
        data = await up.read()
        if len(data) > MAX_UPLOAD:
            raise PMError("VALIDATION", "That file is larger than 5 MB.", "Split the bundle and import it in parts.")
        if data:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                raise PMError("VALIDATION", "The file is not UTF-8 text.")
    mode = str(form.get("mode") or "upsert")
    return text, mode if mode in ("upsert", "create-only") else "upsert"


def _form(request: Request, error: str | None = None, text: str = "", status_code: int = 200):
    st = store()
    return render(request, "import.html", status_code=status_code, page="import", last=importing.last_sync(st),
                  staged=importing.list_plans(st), twins=IMPORT_TWINS, error=error, text=text)


@router.get("/import")
def import_page(request: Request):
    return _form(request)


@router.post("/import/check")
async def import_check(request: Request):
    """Check a pasted or uploaded bundle: build the plan, save it, and open its review page. No record is written.
    A problem with the input re-renders the form with what was entered and a message (status 422)."""
    st = store()
    text = ""
    try:
        text, mode = await read_input(request)
        if not text.strip():
            raise PMError("VALIDATION", "Paste a bundle or choose a file first.")
        header, recs = interchange.read_bundle(text=text)
        pl = importing.build_bundle_plan(st, header, recs, interactive=True, mode=mode)
    except PMError as e:
        return _form(request, e.message + (" " + e.hint if e.hint else ""), text, 422)
    doc = importing.stage(st, pl, web_actor())
    return redirect(f"/import/plans/{doc['id']}")


def _review(request: Request, plan_id: str, status_code: int = 200):
    st = store()
    doc = importing.load_plan(st, plan_id)
    pl = importing.replan(st, doc) if doc["state"] == "pending" and not doc["expired"] else None
    ops = {"create": [], "update": [], "skip": []}
    for o in (pl["operations"] if pl else []):
        ops[o["action"]].append(o)
    projects = [p for p in st.query("project") if not p.get("system")]
    can_apply = bool(pl) and not pl["errors"] and not pl.get("dry_run_only")
    blocked = bool(pl and pl["blocking"])
    return render(request, "import_plan.html", status_code=status_code, page="import", doc=doc, pl=pl, ops=ops, projects=projects,
                  can_apply=can_apply, blocked=blocked, choice_value=choice_value, status_help=STATUS_HELP, twins=IMPORT_TWINS)


@router.get("/import/plans/{plan_id}")
def import_plan(request: Request, plan_id: str):
    return _review(request, plan_id)


async def _choices(request: Request, plan_id: str) -> dict:
    form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
    doc = importing.load_plan(store(), plan_id)
    rows = importing.replan(store(), doc)["projects_found"]
    return importing.parse_choices(rows, form)


@router.post("/import/plans/{plan_id}/choices")
async def import_choices(request: Request, plan_id: str):
    importing.save_choices(store(), plan_id, await _choices(request, plan_id))
    return redirect(f"/import/plans/{plan_id}", "choices-saved")


@router.post("/import/plans/{plan_id}/apply")
async def import_apply(request: Request, plan_id: str):
    """Apply a staged plan as a human. The choices on the page are saved as rules at the same moment."""
    importing.apply_plan(store(), plan_id, web_actor(), await _choices(request, plan_id))
    return redirect("/import/history", "import-applied")


@router.post("/import/plans/{plan_id}/discard")
def import_discard(plan_id: str):
    importing.discard(store(), plan_id, web_actor())
    return redirect("/import", "import-discarded")


@router.get("/import/history")
def import_history(request: Request):
    return render(request, "import_history.html", page="import", rows=importing.history(store()), twins=IMPORT_TWINS)
