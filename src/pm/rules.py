"""Import rules: aliases and tombstones kept in <data>/config/import-rules.yaml.

The file lives in the data directory so it is backed up with the data. Project operations (trash, merge,
restore, undo) write it; the importer reads it. Writes are read-modify-write under the store lock
(mutual exclusion), and the file is replaced atomically so a crash never leaves half a document.
"""

import re
import unicodedata
from pathlib import Path

import yaml

from . import records
from .errors import PMError
from .store import now

RULES_FORMAT = 1


def rules_path(st) -> Path:
    """Location of the rules file inside the data directory."""
    return st.root / "config" / "import-rules.yaml"


def normalise_raw(raw: str) -> str:
    """Normalise a raw project string as lifecycle 7.1 step 2 says: strip, NFKC, collapse whitespace runs
    (string processing with the unicodedata and re modules)."""
    text = unicodedata.normalize("NFKC", str(raw or "")).strip().strip("\"'").strip()
    return re.sub(r"\s+", " ", text)


def load(st) -> dict:
    """Read the rules document. A missing file is an empty document; an unreadable one is an error the
    caller can show, never silently replaced (a write must not destroy a hand edit)."""
    p = rules_path(st)
    if not p.exists():
        return {"rules_format": RULES_FORMAT, "sources": {}, "projects": {}, "tombstones": []}
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if not isinstance(doc, dict):
            raise ValueError("the top level must be a mapping")
        if not isinstance(doc.get("tombstones", []) or [], list) or not isinstance(doc.get("sources", {}) or {}, dict):
            raise ValueError("tombstones must be a list and sources a mapping")
    except Exception as exc:
        raise PMError("VALIDATION", f"The import rules file cannot be read: {str(exc).splitlines()[0]}",
                      "Fix or remove config/import-rules.yaml in the data directory. It was not changed.")
    doc.setdefault("rules_format", RULES_FORMAT)
    doc["sources"] = doc.get("sources") or {}
    doc["projects"] = doc.get("projects") or {}
    doc["tombstones"] = doc.get("tombstones") or []
    return doc


def save(st, doc: dict) -> None:
    """Write the rules document atomically (temp file and rename)."""
    records.atomic_write(rules_path(st), yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, default_flow_style=False))


def tombstones(st) -> list[dict]:
    """The tombstone list, for the importer and the Trash page."""
    return list(load(st)["tombstones"])


def add_tombstone(st, slug: str, reason: str, **extra) -> dict:
    """Record that a project was removed on purpose; replaces an older entry for the same slug."""
    with st.lock():
        doc = load(st)
        entry = {"slug": slug, "reason": reason, "at": now(), **{k: v for k, v in extra.items() if v is not None}}
        doc["tombstones"] = [t for t in doc["tombstones"] if t.get("slug") != slug] + [entry]
        save(st, doc)
    return entry


def remove_tombstone(st, slug: str) -> bool:
    """Drop the tombstone for a slug; True when one existed."""
    with st.lock():
        doc = load(st)
        keep = [t for t in doc["tombstones"] if t.get("slug") != slug]
        if len(keep) == len(doc["tombstones"]):
            return False
        doc["tombstones"] = keep
        save(st, doc)
    return True


def add_aliases(st, source: str, keys: list[str], slug: str) -> list[str]:
    """Map normalised raw strings to a slug for one source. Returns the keys that were new or changed,
    so an undo can remove exactly those."""
    added: list[str] = []
    with st.lock():
        doc = load(st)
        aliases = doc["sources"].setdefault(source, {}).setdefault("aliases", {})
        for k in dict.fromkeys(normalise_raw(k) for k in keys if normalise_raw(k)):
            if aliases.get(k) != slug:
                aliases[k] = slug
                added.append(k)
        save(st, doc)
    return added


def remove_aliases(st, source: str, keys: list[str], slug: str) -> None:
    """Remove alias keys that still point at the given slug (a changed alias is left alone)."""
    with st.lock():
        doc = load(st)
        aliases = (doc["sources"].get(source) or {}).get("aliases") or {}
        for k in keys:
            if aliases.get(k) == slug:
                del aliases[k]
        save(st, doc)
