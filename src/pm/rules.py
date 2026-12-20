"""Import rules: aliases, placeholders, ignores and tombstones kept in <data>/config/import-rules.yaml.

The file lives in the data directory so it is backed up with the data. Project operations (trash, merge,
restore, undo) and `pm rules` write it; the importer reads it. Edits are read-modify-write under the store lock
(mutual exclusion), and the file is replaced atomically so a crash never leaves half a document.
Classification of a raw project string (`classify`) is a pure function: the same input gives the same answer.
"""

import re
import unicodedata
from pathlib import Path

import yaml

from . import records
from .errors import Actor, PMError
from .store import now

RULES_FORMAT = 1
DEFAULT_PLACEHOLDERS = ["unknown", "unassigned", "none", "tbd", "n/a", "-", ""]
DEFAULT_SEPARATOR = " / "
DEFAULT_SKIP_FILES = ["TEMPLATE*", "*.example.md", "README.md"]
PLAIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]*$")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
STATUSES = ("existing", "alias", "new", "messy", "placeholder", "ignored", "tombstoned")


def rules_path(st) -> Path:
    """Location of the rules file inside the data directory."""
    return st.root / "config" / "import-rules.yaml"


def normalise_raw(raw: str) -> str:
    """Normalise a raw project string as lifecycle 7.1 step 2 says: strip, NFKC, collapse whitespace runs
    (string processing with the unicodedata and re modules)."""
    text = unicodedata.normalize("NFKC", str(raw or "")).strip().strip("\"'").strip()
    return re.sub(r"\s+", " ", text)


def _empty() -> dict:
    return {"rules_format": RULES_FORMAT, "sources": {}, "projects": {}, "tombstones": []}


def validate(doc) -> list[str]:
    """Return every problem found in a rules document (an empty list means valid). Walks the structure with
    isinstance checks, so a hand edit with the wrong shape is named instead of crashing the importer later."""
    if not isinstance(doc, dict):
        return ["the top level must be a mapping"]
    bad: list[str] = []
    fmt = doc.get("rules_format", RULES_FORMAT)
    if fmt != RULES_FORMAT:
        bad.append(f"rules_format {fmt!r} is not supported; this app reads {RULES_FORMAT}")
    sources = doc.get("sources") or {}
    if not isinstance(sources, dict):
        bad.append("sources must be a mapping")
        sources = {}
    for name, cfg in sources.items():
        if not isinstance(cfg, dict):
            bad.append(f"sources.{name} must be a mapping")
            continue
        for key in ("placeholders", "skip_files", "ignore"):
            if key in cfg and not (isinstance(cfg[key], list) and all(isinstance(x, str) for x in cfg[key])):
                bad.append(f"sources.{name}.{key} must be a list of strings")
        if "group_separator" in cfg and not (isinstance(cfg["group_separator"], str) and cfg["group_separator"].strip()):
            bad.append(f"sources.{name}.group_separator must be a non-empty string")
        al = cfg.get("aliases")
        if al is not None:
            if not isinstance(al, dict):
                bad.append(f"sources.{name}.aliases must be a mapping")
            else:
                for k, v in al.items():
                    if not (isinstance(v, str) and SLUG.fullmatch(v)):
                        bad.append(f"sources.{name}.aliases[{k!r}] must name a slug (lowercase letters, digits, hyphens)")
    proj = doc.get("projects") or {}
    if not isinstance(proj, dict) or not all(isinstance(v, dict) for v in proj.values()):
        bad.append("projects must be a mapping of slug to a mapping")
    tombs = doc.get("tombstones") or []
    if not isinstance(tombs, list) or not all(isinstance(t, dict) and isinstance(t.get("slug"), str) for t in tombs):
        bad.append("tombstones must be a list of mappings that each have a slug")
    return bad


def load(st) -> dict:
    """Read the rules document. A missing file is an empty document; an unreadable or invalid one is an error the
    caller can show, never silently replaced (a write must not destroy a hand edit)."""
    p = rules_path(st)
    if not p.exists():
        return _empty()
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        problems = validate(doc)
        if problems:
            raise ValueError("; ".join(problems[:3]))
    except Exception as exc:
        raise PMError("VALIDATION", f"The import rules file cannot be read: {str(exc).splitlines()[0]}",
                      "Fix or remove config/import-rules.yaml in the data directory. It was not changed.")
    doc.setdefault("rules_format", RULES_FORMAT)
    doc["sources"] = doc.get("sources") or {}
    doc["projects"] = doc.get("projects") or {}
    doc["tombstones"] = doc.get("tombstones") or []
    return doc


def load_safe(st) -> tuple[dict, str | None]:
    """Like `load`, but an invalid file gives (empty rules, message) instead of an error. The importer uses this:
    it then runs on no rules and the plan is marked dry-run only, so a broken file never stops the app."""
    try:
        return load(st), None
    except PMError as e:
        return _empty(), e.message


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


# ---------- reading rules for one source ----------
def source_config(doc: dict, source: str) -> dict:
    """The effective rules for one source: the file's values with the defaults of lifecycle section 6 filled in."""
    s = (doc.get("sources") or {}).get(source) or {}
    return {
        "placeholders": list(s["placeholders"]) if "placeholders" in s else list(DEFAULT_PLACEHOLDERS),
        "group_separator": s.get("group_separator") or DEFAULT_SEPARATOR,
        "skip_files": list(s["skip_files"]) if "skip_files" in s else list(DEFAULT_SKIP_FILES),
        "aliases": dict(s.get("aliases") or {}),
        "ignore": list(s.get("ignore") or []),
        "projects": dict(doc.get("projects") or {}),
    }


def overlay_map(doc: dict, source: str, project_map: dict | None) -> dict:
    """Return a copy of the rules with a draft-style project map (aliases, projects) laid over it in memory only.
    This keeps `--project-map` working for one release; `pm rules import-map` makes it permanent."""
    if not project_map:
        return doc
    out = {**doc, "sources": {k: dict(v) for k, v in doc["sources"].items()}, "projects": {**doc["projects"]}}
    cfg = out["sources"].setdefault(source, {})
    cfg["aliases"] = {**{normalise_raw(k): v for k, v in (project_map.get("aliases") or {}).items()}, **(cfg.get("aliases") or {})}
    for slug, o in (project_map.get("projects") or {}).items():
        out["projects"].setdefault(slug, dict(o or {}))
    return out


def plain_slug(text: str) -> str:
    """Slug of a name: the same function that names projects, kept in one place."""
    return records.slugify(text, 40)


def candidates(key: str, sep: str, exists: set[str]) -> list[dict]:
    """Proposed projects for a messy name, in the order of lifecycle 7.1 step 6: the text in parentheses when it is
    slug-like, then group and project split at the separator, then the whole string slugified. Regular expressions
    pick the parts; duplicates by slug are dropped."""
    out: list[dict] = []

    def add(slug: str, title: str, group: str | None = None) -> None:
        if SLUG.fullmatch(slug) and all(c["slug"] != slug for c in out):
            out.append({"slug": slug, "title": title, "group": group, "exists": slug in exists})

    m = re.search(r"\(([^()]+)\)", key)
    if m and PLAIN_NAME.fullmatch(m.group(1).strip()):
        add(plain_slug(m.group(1)), m.group(1).strip())
    if sep.strip() and sep in key:
        left, _, right = key.partition(sep)
        left, right = left.strip(), right.strip()
        if left and right:
            add(plain_slug(right), right, left)
    add(plain_slug(key), key)
    return out


def classify(raw: str, cfg: dict, exists: set[str], tombs: dict[str, dict], choice: dict | None = None) -> dict:
    """Decide what an import does with one raw project string (lifecycle 7.1). Returns the normalised key, a status
    from STATUSES, the slug it maps to (when it maps to one), the reason in one sentence and any candidates.

    Order: an ignore rule, then a human decision (a rule alias or a choice made on the review page), then a
    placeholder, then a plain name, then a messy name. A decision a person made is checked before the placeholder
    list so that "remember this" works even for a placeholder such as unknown."""
    key = normalise_raw(raw)
    low = key.casefold()
    row = {"key": key, "raw": str(raw or "").strip(), "status": "", "slug": None, "reason": "", "candidates": [], "group": None, "rule": None}
    ignored = {normalise_raw(x).casefold() for x in cfg["ignore"]}
    if low in ignored or (choice or {}).get("action") == "ignore":
        return {**row, "status": "ignored", "reason": "ignored by " + ("your choice" if choice else "a rule") + "; its tickets are not imported",
                "rule": "choice" if choice else "ignore"}
    target, via = None, None
    if choice and choice.get("action") in ("existing", "create", "unsorted"):
        target, via = ("unsorted" if choice["action"] == "unsorted" else choice.get("slug")), "choice"
        row["group"] = choice.get("group")
    else:
        aliases = {normalise_raw(k).casefold(): v for k, v in cfg["aliases"].items()}
        if low in aliases:
            target, via = aliases[low], "alias"
    if target:
        if target in tombs:
            return {**row, "status": "tombstoned", "slug": target, "rule": "tombstone",
                    "reason": f"removed on purpose, rule {target}"}
        return {**row, "status": "alias", "slug": target, "rule": via,
                "reason": ("your choice maps it to " if via == "choice" else f"alias rule maps it to ") + target}
    if not key or low in {normalise_raw(p).casefold() for p in cfg["placeholders"]} or "{{" in key:
        return {**row, "status": "placeholder", "slug": "unsorted", "reason": "a placeholder, not a project name; the tickets go to Unsorted"}
    if PLAIN_NAME.fullmatch(key):
        slug = plain_slug(key)
        if slug in tombs:
            return {**row, "status": "tombstoned", "slug": slug, "rule": "tombstone", "reason": f"removed on purpose, rule {slug}"}
        if slug in exists:
            return {**row, "status": "existing", "slug": slug, "reason": "a project with this name exists"}
        return {**row, "status": "new", "slug": slug, "reason": "a plain name with no project yet"}
    cands = candidates(key, cfg["group_separator"], exists)
    whole = plain_slug(key)
    if whole in tombs:
        return {**row, "status": "tombstoned", "slug": whole, "rule": "tombstone", "reason": f"removed on purpose, rule {whole}"}
    return {**row, "status": "messy", "candidates": cands,
            "reason": "contains punctuation, so it is not turned into a project without a decision"}


def explain(st, raw: str, source: str = "brain") -> dict:
    """What the next import would do with a raw string, and why (`pm rules explain`). Reads the store's projects and
    the rules; changes nothing. Unattended mode is what a script gets, interactive mode is what the review page offers."""
    doc, err = load_safe(st)
    cfg = source_config(doc, source)
    exists = {p["id"] for p in st.query("project")}
    row = classify(raw, cfg, exists, {t["slug"]: t for t in doc["tombstones"]})
    tickets = [i["ref"] for i in st.query("item", source=source) if normalise_raw((i.get("x-" + source) or {}).get("project_raw", "")).casefold() == row["key"].casefold()]
    unattended = {"messy": "goes to Unsorted with a warning", "new": "goes to Unsorted unless --allow-new-projects is passed"}.get(row["status"])
    interactive = {"messy": "the review page proposes " + (", ".join(c["slug"] for c in row["candidates"]) or "nothing"),
                   "new": f"the review page proposes creating {row['slug']}"}.get(row["status"])
    return {**row, "source": source, "rules_error": err, "tickets_in_store": tickets,
            "unattended": unattended, "interactive": interactive}


# ---------- edits made by a person (CLI, API, web): each writes a rules.update event ----------
def _need_human(actor: Actor) -> None:
    actor.require_human("Changing the import rules", "Run it as a human: pm rules ... --as-human --yes, or use Settings in the web UI.")


def _matching(st, source: str, key: str) -> list[str]:
    """Refs of stored items whose raw project string normalises to key (the 'shows matching tickets' preview)."""
    low = normalise_raw(key).casefold()
    return [i["ref"] for i in st.query("item", source=source)
            if normalise_raw((i.get("x-" + source) or {}).get("project_raw", "")).casefold() == low]


def set_alias(st, actor: Actor, raw: str, slug: str, source: str = "brain") -> dict:
    """Map a raw project string to a slug (human only). Returns what changed and which stored tickets carry the string."""
    _need_human(actor)
    key = normalise_raw(raw)
    if not key:
        raise PMError("VALIDATION", "An alias needs a raw project string.")
    if not SLUG.fullmatch(slug or ""):
        raise PMError("VALIDATION", "An alias target is a slug: lowercase letters, digits and hyphens.", details={"field": "slug"})
    changed = add_aliases(st, source, [key], slug)
    st.event(actor, "rules.update", None, {"op": "alias", "source": source, "raw": key, "slug": slug})
    return {"op": "alias", "source": source, "key": key, "slug": slug, "changed": bool(changed), "matching": _matching(st, source, key)}


def set_ignore(st, actor: Actor, raw: str, source: str = "brain") -> dict:
    """Stop importing the tickets that carry this raw project string (human only)."""
    _need_human(actor)
    key = normalise_raw(raw)
    if not key:
        raise PMError("VALIDATION", "An ignore rule needs a raw project string.")
    with st.lock():
        doc = load(st)
        cfg = doc["sources"].setdefault(source, {})
        lst = cfg.setdefault("ignore", [])
        changed = key.casefold() not in {normalise_raw(x).casefold() for x in lst}
        if changed:
            lst.append(key)
            save(st, doc)
    st.event(actor, "rules.update", None, {"op": "ignore", "source": source, "raw": key})
    return {"op": "ignore", "source": source, "key": key, "changed": changed, "matching": _matching(st, source, key)}


def remove_rule(st, actor: Actor, kind: str, value: str, source: str = "brain") -> dict:
    """Remove one alias, ignore entry or tombstone (human only). Removing a tombstone is how a trashed project can
    come back through an import."""
    _need_human(actor)
    if kind not in ("alias", "ignore", "tombstone"):
        raise PMError("USAGE", "Remove one of: alias, ignore, tombstone.")
    low = normalise_raw(value).casefold()
    removed = False
    if kind == "tombstone":
        removed = remove_tombstone(st, value)
    else:
        with st.lock():
            doc = load(st)
            cfg = doc["sources"].get(source) or {}
            if kind == "alias":
                al = cfg.get("aliases") or {}
                for k in [k for k in al if normalise_raw(k).casefold() == low]:
                    del al[k]
                    removed = True
            else:
                lst = cfg.get("ignore") or []
                keep = [x for x in lst if normalise_raw(x).casefold() != low]
                removed = len(keep) != len(lst)
                if removed:
                    cfg["ignore"] = keep
            if removed:
                save(st, doc)
    if not removed:
        raise PMError("NOT_FOUND", f"No {kind} rule matches {value!r}.", "See the rules with: pm rules show")
    st.event(actor, "rules.update", None, {"op": f"remove-{kind}", "source": source, "value": value})
    return {"op": f"remove-{kind}", "value": value, "removed": True}


def import_map(st, actor: Actor, path: str, source: str = "brain") -> dict:
    """One-time conversion of a draft project map (aliases and projects) into the rules file (human only). Existing
    rules win over the map, so running it twice changes nothing."""
    _need_human(actor)
    p = Path(path)
    if not p.is_file():
        raise PMError("NOT_FOUND", f"No file at {path}.")
    try:
        m = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise PMError("VALIDATION", f"The project map is not valid YAML: {str(exc).splitlines()[0]}")
    if not isinstance(m, dict):
        raise PMError("VALIDATION", "The project map must be a mapping with aliases and projects.")
    aliases = {k: v for k, v in (m.get("aliases") or {}).items() if isinstance(v, str)}
    bad = [k for k, v in aliases.items() if not SLUG.fullmatch(v)]
    if bad:
        raise PMError("VALIDATION", f"These aliases do not name a slug: {', '.join(map(repr, bad))}.")
    known = {normalise_raw(x).casefold() for x in (load(st)["sources"].get(source, {}).get("aliases") or {})}
    added_aliases = 0
    for k, v in aliases.items():
        if normalise_raw(k).casefold() not in known:
            added_aliases += len(add_aliases(st, source, [k], v))
    added_projects = 0
    with st.lock():
        doc = load(st)
        for slug, o in (m.get("projects") or {}).items():
            if isinstance(o, dict) and slug not in doc["projects"]:
                doc["projects"][slug] = {k: v for k, v in o.items() if isinstance(v, (str, type(None)))}
                added_projects += 1
        save(st, doc)
    st.event(actor, "rules.update", None, {"op": "import-map", "source": source, "aliases": added_aliases, "projects": added_projects})
    return {"op": "import-map", "aliases_added": added_aliases, "projects_added": added_projects}


def apply_choices(st, actor: Actor, source: str, rows: list[dict], choices: dict[str, dict]) -> dict:
    """Save the decisions made on the review page as rules, so the next import is deterministic and silent.
    `create` also stores the title, module, type and group as defaults for the new project."""
    saved = {"alias": 0, "ignore": 0}
    by_key = {r["key"]: r for r in rows}
    for key, ch in choices.items():
        if key not in by_key:
            continue
        act = ch.get("action")
        if act == "ignore":
            set_ignore(st, actor, key, source)
            saved["ignore"] += 1
        elif act in ("existing", "create", "unsorted"):
            slug = "unsorted" if act == "unsorted" else ch["slug"]
            set_alias(st, actor, key, slug, source)
            saved["alias"] += 1
            if act == "create":
                with st.lock():
                    doc = load(st)
                    d = doc["projects"].setdefault(slug, {})
                    for f in ("title", "group", "module", "project_type"):
                        if ch.get(f) and f not in d:
                            d[f] = ch[f]
                    save(st, doc)
    return saved
