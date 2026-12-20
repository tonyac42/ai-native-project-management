"""Web screens for one item (S5), the Inbox (S10) and Approvals (S11). Web sessions are class 'human'.

Each action here calls the same Store function as its CLI and API twin, then redirects (303) to a validated local path.
"""

from fastapi import APIRouter, Form, Request
from markupsafe import Markup

from . import lifecycle, markdown_safe
from .errors import PMError
from .hardening import web_actor
from .store import is_mirrored, read_only_message
from .ui import redirect, render, store

router = APIRouter()

ITEM_TWINS = {
    "log": 'pm item log <ref> "..."',
    "ready": "pm item set <ref> ready=true --as-human --yes",
    "flag": "pm item set <ref> blocked=true human-required=true",
    "status": "pm item move <ref> <status>",
    "priority": "pm item set <ref> priority=P1",
    "move": "pm item set <ref> project=<slug> --as-human --yes",
    "answer": 'pm question answer <id> "..." --as-human --yes',
    "approve": "pm gate approve <id> --reason \"...\" --as-human --yes",
    "reject": "pm gate reject <id> --reason \"...\" --as-human --yes",
}
LOG_NOTE = "Nothing has been logged yet."


def last_log_line(rec: dict) -> str:
    """The newest line in an item's Log section or, for a mirrored item, the newest note made here."""
    notes = (rec.get("x-pm") or {}).get("log") or []
    if notes:
        return notes[-1]
    body = rec.get("body") or ""
    if "## Log" in body:
        lines = [ln[2:] for ln in body.split("## Log", 1)[1].splitlines() if ln.startswith("- ")]
        if lines:
            return lines[-1]
    return ""


def _link_targets(st, refs: list[str]) -> list[dict]:
    """Each ref with its title when the record exists (a missing one is shown as plain text, never a broken link)."""
    out = []
    for r in refs:
        rec = st.get(r)
        out.append({"ref": r, "title": rec["title"] if rec else None, "id": r.split("/")[-1]})
    return out


@router.get("/item/{ref:path}")
def item_page(request: Request, ref: str):
    """S5: the whole item. Mirrored items show source-owned fields read-only with one sentence (lifecycle section 5)."""
    st = store()
    rec = st.find_item(ref)
    mirrored = is_mirrored(rec)
    proj = st.get(f"pm:project/{rec['project']}")
    body = rec.get("body") or ""
    done, total = markdown_safe.checkbox_progress(body)
    blocks = [i for i in st.query("item") if rec["ref"] in (i.get("depends_on") or [])]
    history = st.events(100, ref=rec["ref"])
    movable = [p for p in st.query("project") if not p.get("system") and p["status"] != "archived" and p["id"] != rec["project"]]
    sentence = " ".join(read_only_message(rec)) if mirrored else ""
    return render(request, "item.html", page="item", rec=rec, mirrored=mirrored, proj=proj, body_html=Markup(markdown_safe.render(body)),
                  progress=(done, total), notes=(rec.get("x-pm") or {}).get("log") or [], depends=_link_targets(st, rec.get("depends_on") or []),
                  blocks=blocks, history=history, movable=movable, sentence=sentence, twins=ITEM_TWINS,
                  brain_ready=bool((rec.get(f"x-{rec['source']}") or {}).get("ready")))


@router.post("/item/log")
def item_log(ref: str = Form(...), text: str = Form(""), next: str = Form("")):
    rec = store().item_log(ref, text, web_actor())
    return redirect(next or f"/item/{rec['ref']}", "item-logged", None, fallback=f"/item/{rec['ref']}")


@router.post("/item/ready")
def item_ready(ref: str = Form(...), value: str = Form(...), next: str = Form("")):
    """Set or clear the app's own ready flag. It is local to this app even for a mirrored item (lifecycle section 5)."""
    rec = store().item_set(ref, {"ready": value == "true"}, web_actor())
    return redirect(next or f"/item/{rec['ref']}", "item-updated", None, fallback=f"/item/{rec['ref']}")


@router.post("/item/move")
def item_move(ref: str = Form(...), project: str = Form(...), next: str = Form("")):
    rec = lifecycle.move_item(store(), ref, project, web_actor())
    return redirect(f"/item/{rec['ref']}", "item-moved")


# ---------- S10: Inbox ----------
@router.get("/inbox")
def inbox(request: Request):
    """Open questions grouped by project, newest first; answered ones are kept in a collapsed list."""
    st = store()
    titles = {p["id"]: p["title"] for p in st.query("project")}
    open_q = st.questions("open")
    groups: dict[str, list[dict]] = {}
    for q in open_q:
        groups.setdefault(q.get("project") or "", []).append(q)
    ordered = [(slug, titles.get(slug, slug) if slug else "No project", rows) for slug, rows in sorted(groups.items(), key=lambda kv: (kv[0] == "", kv[0]))]
    return render(request, "inbox.html", page="inbox", groups=ordered, answered=st.questions("answered"), open_count=len(open_q), twins=ITEM_TWINS)


@router.post("/inbox/{qid}/answer")
def inbox_answer(qid: str, answer: str = Form(""), next: str = Form("")):
    store().question_answer(qid, answer, web_actor())
    return redirect(next or "/inbox", "question-answered", None, fallback="/inbox")


# ---------- S11: Approvals ----------
def gate_action(st, g: dict) -> str:
    """The exact change approving a gate would make, in one sentence, from the project's phases."""
    try:
        p = st.project(g["project"])
    except PMError:
        return "Approve or reject this request. Its project no longer exists."
    stages = st.registry.stages(p)
    ids = [s["id"] for s in stages]
    titles = {s["id"]: s["title"] for s in stages}
    stage = g.get("stage")
    if not stage:
        return f"Approve this request for {p['title']}. No phase changes."
    if p.get("stage") != stage:
        return f"Approve this request for {p['title']}. The project is no longer in {titles.get(stage, stage)}, so no phase changes."
    i = ids.index(stage) if stage in ids else -1
    if 0 <= i + 1 < len(ids):
        return f"Advance {p['title']} from {titles[stage]} to {titles[ids[i + 1]]}."
    return f"Mark {p['title']} as finished: {titles.get(stage, stage)} is its last phase."


@router.get("/approvals")
def approvals(request: Request):
    """Every pending gate with its evidence (linked items and their newest log line) and what approving would do."""
    st = store()
    rows = []
    for g in st.gates(None, "pending"):
        ev = []
        for ref in g.get("evidence") or []:
            rec = st.get(ref) if isinstance(ref, str) else None
            ev.append({"ref": ref, "title": rec["title"] if rec else None, "last": last_log_line(rec) if rec else ""})
        quiet = st.get(f"pm:project/{g['project']}") or {}
        rows.append({**g, "evidence_items": ev, "action": gate_action(st, g),
                     "quiet": bool(quiet.get("hidden") or quiet.get("status") == "archived")})
    return render(request, "approvals.html", page="approvals", gates=rows, twins=ITEM_TWINS)
