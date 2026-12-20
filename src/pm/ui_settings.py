"""Settings (S12): appearance, sample data, the import rules, the index, storage and about.

Each action is a POST that redirects to /settings with a notice. The result of the last index rebuild is kept in a small
file inside the index folder (a cache), so the page can show unreadable records after the redirect.
"""

import json

from fastapi import APIRouter, Form, Request

from . import FORMAT_VERSION, __version__, rules, sample
from .errors import PMError
from .hardening import web_actor
from .store import now
from .ui import redirect, render, store

router = APIRouter()
SETTINGS_TWINS = {
    "sample": "pm sample load --as-human --yes   ·   pm sample remove --as-human --yes",
    "rules": "pm rules show   ·   pm rules remove alias|ignore|tombstone <value> --as-human --yes",
    "index": "pm reindex",
    "storage": "pm doctor",
}


def _last_reindex(st) -> dict | None:
    f = st.root / "index" / "last-reindex.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    except (OSError, ValueError):
        return None


@router.get("/settings")
def settings(request: Request):
    st = store()
    doc, err = rules.load_safe(st)
    sources = sorted(set(doc["sources"]) | {"brain"})
    cfgs = {s: rules.source_config(doc, s) for s in sources}
    return render(request, "settings.html", page="settings", sample=sample.status(st), rules_error=err, cfgs=cfgs, tombstones=doc["tombstones"],
                  project_defaults=doc["projects"], reindex=_last_reindex(st), storage=st.storage_check(), about_version=__version__,
                  fmt=FORMAT_VERSION, modules=st.registry.summary(), module_errors=st.registry.errors, twins=SETTINGS_TWINS)


@router.post("/settings/sample/load")
def sample_load():
    sample.load(store(), web_actor())
    return redirect("/settings", "sample-loaded")


@router.post("/settings/sample/remove")
def sample_remove():
    sample.remove(store(), web_actor())
    return redirect("/settings", "sample-removed")


@router.post("/settings/rules/remove")
def rules_remove(kind: str = Form(...), value: str = Form(...), source: str = Form("brain")):
    rules.remove_rule(store(), web_actor(), kind, value, source)
    return redirect("/settings", "rules-removed")


@router.post("/settings/reindex")
def reindex():
    """Rebuild the index and keep the report (records indexed, files that could not be read) for the page to show."""
    st = store()
    report = st.reindex_report()
    st.event(web_actor(), "index.rebuild", None, {"records": report["records"], "unreadable": len(report["unreadable"])})
    (st.root / "index").mkdir(parents=True, exist_ok=True)
    (st.root / "index" / "last-reindex.json").write_text(json.dumps({**report, "at": now()}), encoding="utf-8")
    return redirect("/settings", "index-rebuilt")
