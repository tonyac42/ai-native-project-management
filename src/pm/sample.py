"""Sample data: one fictional project that shows the core serving a module other than the first one built.

It is never loaded by an import or by the populate script. A person loads it on purpose (Settings, or `pm sample load`)
and removes it the same way. Every sample record carries origin {kind: sample}, so removal finds exactly those records.
"""

from importlib import resources

from . import interchange, lifecycle
from .errors import Actor, PMError

BUNDLE = "sample-skill.pm-bundle.jsonl"


def bundle_text() -> str:
    """The bundled sample bundle (package data, so it is present wherever the package is installed)."""
    return resources.files("pm.samples").joinpath(BUNDLE).read_text(encoding="utf-8")


def sample_projects(st) -> list[dict]:
    """Projects whose origin says they are sample data."""
    return [p for p in st.query("project") if (p.get("origin") or {}).get("kind") == "sample"]


def status(st) -> dict:
    """What loading would add and what removing would take away, for Settings and `pm sample status`."""
    header, recs = interchange.read_bundle(text=bundle_text())
    loaded = sample_projects(st)
    return {"loaded": bool(loaded), "projects": [p["id"] for p in loaded],
            "items": sum(len(st.query("item", project=p["id"])) for p in loaded),
            "would_add": {"projects": sum(1 for r in recs if r["type"] == "project"), "items": sum(1 for r in recs if r["type"] == "item")}}


def load(st, actor: Actor) -> dict:
    """Add the sample project (human only). Refuses when it is already there, so it never doubles."""
    actor.require_human("Loading the sample project", "Use Settings in the web UI, or: pm sample load --as-human --yes")
    with st.lock():
        if sample_projects(st):
            raise PMError("CONFLICT", "The sample project is already loaded.", "Remove it first with: pm sample remove")
        header, recs = interchange.read_bundle(text=bundle_text())
        pl = interchange.plan(st, recs, header)
        done = interchange.apply(st, pl, actor, header.get("id", "sample"))
        st.event(actor, "sample.load", None, {"counts": done})
        return {"counts": done, "projects": [r["id"] for r in recs if r["type"] == "project"]}


def remove(st, actor: Actor) -> dict:
    """Move every sample project to the trash in one operation (human only). No tombstone is written, so the sample can be
    loaded again. Records that carry the sample origin outside those projects are reported, not touched."""
    actor.require_human("Removing the sample project", "Use Settings in the web UI, or: pm sample remove --as-human --yes")
    with st.lock():
        projects = sample_projects(st)
        if not projects:
            raise PMError("NOT_FOUND", "No sample data is loaded.")
        removed = []
        for p in projects:
            entry = lifecycle._move_to_trash(st, p, actor, "sample", tombstone=False)
            st.event(actor, "sample.remove", p["ref"], {"entry": entry["id"], "items": entry["items"]})
            removed.append({"slug": p["id"], "entry": entry["id"], "items": entry["items"]})
        left = [r["ref"] for r in st.query("item") if (r.get("origin") or {}).get("kind") == "sample"]
        return {"removed": removed, "left": left}
