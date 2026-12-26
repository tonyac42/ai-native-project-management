"""Interchange format: validation, bundle reading, dry-run planning, apply, export.

Records are Markdown with front matter (or the same fields as JSON). See docs/interchange.md.
"""

import hashlib
import json
import re
from importlib import resources
from pathlib import Path

import jsonschema
import yaml

from . import FORMAT_VERSION, records
from .errors import Actor, PMError
from .store import now

_SCHEMA_CACHE: dict[str, dict] = {}
MAX_BODY = 1_000_000          # characters of body in one record
MAX_BUNDLE_BYTES = 50 * 1024 * 1024
MAX_BUNDLE_RECORDS = 10_000
MAX_RECORD_FILE = 5 * 1024 * 1024
TYPES = ["project", "item", "gate", "question", "decision", "note", "artifact", "prompt", "dialogue", "run", "bundle"]
# Fields the local app owns; an import never overwrites them.
LOCAL_ONLY = {"ready", "imported", "x-pm", "ref", "created", "updated"}
# Item fields a mirror never overwrites after the item exists (lifecycle section 5), besides the ones a person edited.
LOCAL_ITEM_FIELDS = {"tags", "space", "task_type", "effectivity", "stage", "due"}


def schema(name: str) -> dict:
    if name not in _SCHEMA_CACHE:
        _SCHEMA_CACHE[name] = json.loads(resources.files("pm.schemas").joinpath(f"{name}.json").read_text("utf-8"))
    return _SCHEMA_CACHE[name]


def schema_names() -> list[str]:
    """Every JSON Schema shipped with the app, by file name."""
    return sorted(p.name[:-5] for p in resources.files("pm.schemas").iterdir() if p.name.endswith(".json"))


def validate_record(rec: dict) -> list[str]:
    """Return a list of human-readable errors (empty means valid)."""
    errs: list[str] = []
    fm = {k: v for k, v in rec.items() if k != "body"}
    major = str(fm.get("pm_format", "")).split(".")[0]
    if major != FORMAT_VERSION.split(".")[0]:
        return [f"pm_format {fm.get('pm_format')!r} has an unknown major version; this app reads {FORMAT_VERSION.split('.')[0]}.x"]
    fm = {k: (str(v) if k == "id" else v) for k, v in fm.items()}
    if len(str(rec.get("body") or "")) > MAX_BODY:
        errs.append(f"body: larger than {MAX_BODY} characters")
    # A bundle header is not a record: it has its own schema and no created or updated dates.
    names = ("bundle",) if fm.get("type") == "bundle" else ("envelope", fm.get("type") if fm.get("type") in schema_names() else None)
    for name in names:
        if not name:
            continue
        for e in jsonschema.Draft202012Validator(schema(name)).iter_errors(fm):
            errs.append(f"{'/'.join(str(p) for p in e.absolute_path) or '(record)'}: {e.message}")
    return errs


def example_types() -> list[str]:
    """Record types `pm example` can print: every record type plus `bundle`."""
    return [t for t in TYPES if t != "bundle"] + ["bundle"]


def example(rtype: str):
    """A valid example record of a type (a list of records, header first, for `bundle`)."""
    base = {"pm_format": FORMAT_VERSION, "type": rtype, "id": "example-1", "source": "pm", "created": "2026-01-01", "updated": "2026-01-01"}
    extra = {
        "item": {"title": "Write the importer", "project": "example-project", "kind": "task", "status": "backlog",
                 "priority": "P2", "ready": False, "estimate": {"unit": "tokens", "value": 10000}, "body": "## Goal\nExample."},
        "project": {"id": "example-project", "title": "Example project", "slug": "example-project", "status": "active",
                    "module": None, "project_type": "generic", "autonomy": "propose"},
        "gate": {"title": "Review the plan", "project": "example-project", "status": "pending"},
        "question": {"id": "Q-0001", "title": "Which format should the report use?", "project": "example-project", "status": "open"},
        "decision": {"id": "D-0001", "title": "Keep records as plain files", "label": "confirmed", "date": "2026-01-01"},
        "note": {"id": "N-0001", "title": "Idea", "tags": ["example"], "space": "problem", "body": "A short note."},
        "artifact": {"id": "A-0001", "title": "notes.txt", "filename": "notes.txt", "media_type": "text/plain", "size": 12,
                     "sha256": "0" * 64, "retention": "keep"},
        "prompt": {"id": "P-0001", "title": "Scope one task", "purpose": "scope", "status": "draft"},
        "dialogue": {"id": "T-0001", "title": "Discovery chat", "turns": [{"who": "person", "text": "Hello"}]},
        "run": {"id": "R-0001", "title": "First run", "agent": "example-agent", "item": "pm:item/0001", "status": "requested"},
    }.get(rtype, {"title": "Example"})
    if rtype == "bundle":
        head = {"pm_format": FORMAT_VERSION, "type": "bundle", "id": "example-bundle", "source": "example-agent", "mode": "upsert",
                "generated": "2026-01-01"}
        proj = example("project")
        item = {**example("item"), "id": "0001", "ref": "example-agent:item/0001", "source": "example-agent"}
        return [head, {**proj, "source": "example-agent", "ref": "example-agent:project/example-project"}, item]
    ex = {**base, **extra}
    ex["ref"] = records.ref_of(ex)
    return ex


# ---------- reading bundles ----------
def read_bundle(path: str | None = None, text: str | None = None) -> tuple[dict, list[dict]]:
    """Read a bundle directory (bundle.yaml + records), a .jsonl file, or JSONL/JSON text."""
    if text is None:
        p = Path(path)
        if p.is_dir():
            return _read_dir(p)
        if p.stat().st_size > MAX_BUNDLE_BYTES:
            raise PMError("VALIDATION", f"{p.name} is larger than {MAX_BUNDLE_BYTES // (1024 * 1024)} MB.")
        text = p.read_text(encoding="utf-8")
    if len(text) > MAX_BUNDLE_BYTES:
        raise PMError("VALIDATION", f"The bundle is larger than {MAX_BUNDLE_BYTES // (1024 * 1024)} MB.")
    text = text.strip()
    if text.startswith("```"):  # a pasted fenced bundle from a chat assistant
        text = "\n".join(ln for ln in text.splitlines() if not ln.startswith("```"))
    recs: list[dict] = []
    try:
        doc = json.loads(text)
        recs = doc.get("records", []) if isinstance(doc, dict) and "records" in doc else (doc if isinstance(doc, list) else [doc])
    except json.JSONDecodeError:
        for n, ln in enumerate(text.splitlines(), 1):
            if ln.strip():
                try:
                    recs.append(json.loads(ln))
                except json.JSONDecodeError as exc:
                    raise PMError("VALIDATION", f"Line {n} is not valid JSON: {exc.msg}.")
    recs = [r for r in recs if isinstance(r, dict)] if all(isinstance(r, dict) for r in recs) else _not_objects()
    if len(recs) > MAX_BUNDLE_RECORDS:
        raise PMError("VALIDATION", f"A bundle holds at most {MAX_BUNDLE_RECORDS} records.")
    header = next((r for r in recs if r.get("type") == "bundle"), {})
    return header, [r for r in recs if r.get("type") != "bundle"]


def _not_objects():
    raise PMError("VALIDATION", "Every record in a bundle must be a JSON object.")


def _read_dir(d: Path) -> tuple[dict, list[dict]]:
    """Read a bundle directory: bundle.yaml names the record files. Paths that leave the directory, symbolic links, files that are
    too large and blobs whose hash does not match are refused. The header gets `_blobs`: {sha256: path} for blobs/<sha256> files."""
    man = d / "bundle.yaml"
    if not man.exists() or man.is_symlink():
        raise PMError("VALIDATION", f"{d} has no bundle.yaml.")
    header = yaml.safe_load(man.read_text(encoding="utf-8")) or {}
    if not isinstance(header, dict):
        raise PMError("VALIDATION", "bundle.yaml must be a mapping.")
    listed = header.get("records") or []
    if not isinstance(listed, list) or len(listed) > MAX_BUNDLE_RECORDS:
        raise PMError("VALIDATION", f"records must be a list of at most {MAX_BUNDLE_RECORDS} file names.")
    recs = []
    root = d.resolve()
    for name in listed:
        if not isinstance(name, str) or not name or "\0" in name:
            raise PMError("VALIDATION", f"Record path {name!r} is not a file name.")
        raw = d / name
        f = raw.resolve()
        if raw.is_symlink() or any(part.is_symlink() for part in raw.parents if part != d and d in part.parents):
            raise PMError("VALIDATION", f"Record path {name} goes through a symbolic link.")
        if root not in f.parents:  # reject path traversal and absolute paths
            raise PMError("VALIDATION", f"Record path {name} escapes the bundle directory.")
        if not f.is_file():
            raise PMError("VALIDATION", f"Listed record {name} does not exist.")
        if f.stat().st_size > MAX_RECORD_FILE:
            raise PMError("VALIDATION", f"Record file {name} is larger than {MAX_RECORD_FILE // (1024 * 1024)} MB.")
        recs.append(records.parse(f.read_text(encoding="utf-8")))
    blobs = {}
    bdir = d / "blobs"
    if bdir.is_dir() and not bdir.is_symlink():
        for f in sorted(bdir.iterdir()):
            if f.is_symlink() or not f.is_file() or not re.fullmatch(r"[0-9a-f]{64}", f.name):
                raise PMError("VALIDATION", f"blobs/{f.name} is not a blob named by its SHA-256.")
            if hashlib.sha256(f.read_bytes()).hexdigest() != f.name:
                raise PMError("VALIDATION", f"blobs/{f.name} does not match its hash.")
            blobs[f.name] = str(f)
    header = {k: v for k, v in header.items()}
    if blobs:
        header["_blobs"] = blobs
    return header, recs


# ---------- planning and applying ----------
def _normalise(rec: dict, header: dict) -> dict:
    r = dict(rec)
    r.pop("_lazy", None)  # a transient marker set by importing.resolve; never stored
    r.setdefault("pm_format", FORMAT_VERSION)
    r.setdefault("source", header.get("source", "pm"))
    r["id"] = str(r.get("id", ""))
    if "body" in r:
        r["body"] = records.canonical_body(r["body"])
    r["ref"] = records.ref_of(r)
    now = header.get("generated") or "1970-01-01"
    r.setdefault("created", now)
    r.setdefault("updated", r["created"])
    if r["type"] == "item":
        r["ready"] = False  # gate safety: an import can never approve anything
        r.setdefault("kind", "task")
        r.setdefault("status", "backlog")
        r["imported"] = True
    return r


def _cmp(rec: dict) -> dict:
    return {k: v for k, v in rec.items() if k not in LOCAL_ONLY}


def _raw_of(rec: dict, source: str) -> str:
    """The project string the source wrote for a record, normalised (x-<source>.project_raw), or '' when unknown."""
    from .rules import normalise_raw

    return normalise_raw((rec.get(f"x-{source}") or {}).get("project_raw", ""))


def merge_record(existing: dict, rec: dict, header: dict) -> tuple[dict, list[str]]:
    """Field ownership (lifecycle section 5): combine a stored record with an incoming one. Returns the merged record and
    the names of incoming fields that differed but were kept as local.

    * A project from an adapter is create-once: only x-<source> and external_ids are refreshed.
    * An item takes the incoming value of every field except: bookkeeping (ready, imported, x-pm, ref, created, updated),
      fields named in x-pm.local_fields, the local-only item fields when the source is an adapter, and `project` when the
      item is pinned or when the source's own project string has not changed since the last import. The last rule means a
      change in the import rules alone never moves a ticket that is already filed."""
    source = header.get("source") or "pm"
    adapter = source != "pm"
    if rec["type"] == "project" and adapter:
        keep_x = {f"x-{source}", "external_ids"}
        merged = {**existing, **{k: v for k, v in rec.items() if k in keep_x}}
        if "external_ids" in rec:
            merged["external_ids"] = {**(existing.get("external_ids") or {}), **rec["external_ids"]}
        kept = sorted(k for k in rec if k not in LOCAL_ONLY and k not in keep_x and rec[k] != existing.get(k))
        return merged, kept
    xpm = existing.get("x-pm") or {}
    protected = set(xpm.get("local_fields") or [])
    if adapter and rec["type"] == "item":
        protected |= LOCAL_ITEM_FIELDS
    if xpm.get("project_pinned"):
        protected.add("project")
    elif adapter and rec["type"] == "item" and rec.get("project") != existing.get("project"):
        known = "project_raw" in (existing.get(f"x-{source}") or {})  # records from an older import did not keep it
        if not known or _raw_of(rec, source) == _raw_of(existing, source):
            protected.add("project")
    merged = {**existing, **{k: v for k, v in rec.items() if k not in LOCAL_ONLY and k not in protected}}
    kept = sorted(k for k in protected if k in rec and k not in LOCAL_ONLY and rec[k] != existing.get(k))
    return merged, kept


def plan(store, recs: list[dict], header: dict | None = None, mode: str = "upsert", on_conflict: str = "off") -> dict:
    """Compare incoming records with the store and change nothing. The result lists create, update and skip
    operations (with `changed` and `kept` field names for updates), errors, and the review data an adapter attached to the
    header (`x-import`): source, projects found, skipped files, warnings, blocking problems."""
    header = header or {}
    mode = header.get("mode", mode)
    ops, errors, seen, conflicts = [], [], set(), []
    project_ids = {r["id"] for r in recs if r.get("type") == "project"}
    for n, raw in enumerate(recs, 1):
        try:
            rec = _normalise(raw, header)
        except Exception as exc:
            errors.append({"index": n, "errors": [str(exc)]})
            continue
        errs = validate_record(rec)
        if rec["ref"] in seen:
            errs.append("duplicate ref in bundle")
        seen.add(rec["ref"])
        if rec.get("type") == "item" and rec.get("project") not in project_ids and not _project_exists(store, rec.get("project")):
            errs.append(f"unknown project {rec.get('project')!r}")
        if errs:
            errors.append({"index": n, "ref": rec.get("ref"), "errors": errs})
            continue
        existing = _find_existing(store, rec)
        if existing is None:
            ops.append({"action": "create", "ref": rec["ref"], "type": rec["type"], "record": rec, "lazy": bool(raw.get("_lazy"))})
        else:
            merged, kept = merge_record(existing, rec, header)
            if mode == "create-only" or _cmp(merged) == _cmp(existing):
                ops.append({"action": "skip", "ref": existing["ref"], "type": rec["type"], "record": existing, "kept": kept})
            else:
                changed = sorted(k for k in _cmp(merged) if _cmp(merged).get(k) != _cmp(existing).get(k))
                if on_conflict != "off" and _stale(rec, existing):
                    conflicts.append({"ref": existing["ref"], "changed": changed, "stored_updated": str(existing.get("updated")),
                                      "incoming_updated": str(rec.get("updated"))})
                    ops.append({"action": "skip" if on_conflict in ("skip", "newer") else "conflict", "ref": existing["ref"],
                                "type": rec["type"], "record": existing, "changed": changed, "kept": kept, "conflict": True})
                    continue
                ops.append({"action": "update", "ref": existing["ref"], "type": rec["type"], "record": merged, "changed": changed,
                            "kept": kept})
    ops, lazy = _drop_unused_projects(ops, header)
    counts = {a: sum(1 for o in ops if o["action"] == a) for a in ("create", "update", "skip")}
    counts["invalid"] = len(errors)
    unresolved = sum(1 for o in ops if o["action"] == "conflict")
    if unresolved:
        counts["conflict"] = unresolved
    xi = header.get("x-import") or {}
    kept_total = sum(len(o.get("kept") or []) for o in ops)
    return {"counts": counts, "operations": [{k: v for k, v in o.items() if k not in ("record", "lazy")} for o in ops],
            "errors": errors, "_ops": ops, "kept_local": kept_total, "lazy_projects": lazy,
            "source": xi.get("source"), "projects_found": xi.get("projects_found", []), "skipped_files": xi.get("skipped", []),
            "warnings": xi.get("warnings", []), "blocking": list(xi.get("blocking", [])), "tombstoned": xi.get("tombstoned", []),
            "mode": mode, "conflicts": conflicts, "unresolved_conflicts": unresolved, "on_conflict": on_conflict,
            "blobs": header.get("_blobs") or {}}


def _stamp(value) -> str:
    """An ISO date or datetime as a string that sorts in time order (a bare date counts as the start of that day)."""
    t = str(value or "").replace(" ", "T")
    return t if "T" in t else t + "T00:00:00"


def _stale(incoming: dict, stored: dict) -> bool:
    return _stamp(incoming.get("updated")) < _stamp(stored.get("updated"))


def _drop_unused_projects(ops: list[dict], header: dict) -> tuple[list[dict], list[str]]:
    """An import never creates a project that no ticket in this plan will end up in (for example Unsorted, when every
    ticket that would go there is already filed); only projects the resolver marked lazy are dropped. Returns the kept operations and the slugs that were dropped."""
    used = {o["record"].get("project") for o in ops if o["type"] == "item" and o["action"] in ("create", "update")}
    keep, dropped = [], []
    for o in ops:
        if o["type"] == "project" and o["action"] == "create" and o.get("lazy") and o["record"]["id"] not in used:
            dropped.append(o["record"]["id"])
        else:
            keep.append(o)
    return keep, dropped


def _project_exists(store, slug) -> bool:
    return bool(slug) and any(p["id"] == slug for p in store.query("project"))


def _find_existing(store, rec: dict) -> dict | None:
    hit = store.get(rec["ref"])
    if hit:
        return hit
    src = rec.get("source")
    key = (rec.get("external_ids") or {}).get(src)
    if key:
        for r in store.query(rec["type"], source=src):
            if (r.get("external_ids") or {}).get(src) == key:
                return r
    return None


def apply(store, plan_: dict, actor: Actor, bundle_id: str = "adhoc", plan_id: str | None = None) -> dict:
    """Apply a plan, all or nothing. Checks first (human actor, no invalid record, no unresolved conflict or project name), then
    writes under one lock hold while keeping the bytes of every file it touches; if any write fails, every touched file is put
    back as it was (or removed if it was new), the index is rebuilt and the error is raised. Nothing is ever deleted by an import."""
    actor.require_human("Applying an import", "Run a dry run, then apply as a human: the Import page, or pm import ... --apply --as-human")
    if plan_["errors"]:
        raise PMError("VALIDATION", f"{len(plan_['errors'])} record(s) failed validation; nothing was applied.", details=plan_["errors"][:20])
    if plan_.get("unresolved_conflicts"):
        raise PMError("CONFLICT", f"{plan_['unresolved_conflicts']} record(s) conflict with a later stored record; nothing was applied.",
                      "Choose with --on-conflict skip or --on-conflict newer.", details=plan_["conflicts"][:20])
    if plan_.get("dry_run_only"):
        raise PMError("VALIDATION", "The import rules file is invalid, so imports are dry-run only.",
                      "Fix or remove config/import-rules.yaml in the data directory, then check again.", details=plan_.get("rules_error"))
    if plan_.get("blocking"):
        raise PMError("VALIDATION", "Some project names need a decision before this can be applied.", "Resolve them on the review page.",
                      details=plan_["blocking"][:20])
    store.guard()
    order = {"project": 0}
    done = {"create": 0, "update": 0, "skip": 0}
    touched: list[tuple[Path, bytes | None]] = []
    with store.lock():
        try:
            for op in sorted(plan_["_ops"], key=lambda o: order.get(o["type"], 1)):
                done[op["action"]] += 1
                if op["action"] == "skip":
                    continue
                rec = dict(op["record"])
                if op["action"] == "create" and rec["type"] == "item":
                    rec["ready"] = False
                if rec["type"] == "project" and not rec.get("stage"):
                    stages = store.registry.stages(rec)
                    rec["stage"] = stages[0]["id"] if stages else None
                for k in ("created", "updated"):
                    if str(rec.get(k, "")).startswith("1970"):
                        rec[k] = now()
                rec["x-pm"] = {**rec.get("x-pm", {}), "imported_by": actor.name, "bundle": bundle_id}
                _remember(store, rec, touched)
                store.save(rec, actor, f"import.{op['action']}", bundle_id)
                _store_blob(store, rec, plan_.get("blobs") or {}, touched)
        except BaseException:
            _roll_back(store, touched)
            store.event(actor, "import.rollback", None, {"bundle": bundle_id, "restored": len(touched)})
            raise
        store.event(actor, "import.apply", None, {"bundle": bundle_id, "plan_id": plan_id, "counts": done, "source": plan_.get("source"),
                                                  "kept_local": plan_.get("kept_local", 0), "skipped_files": len(plan_.get("skipped_files") or []),
                                                  "warnings": len(plan_.get("warnings") or []), "conflicts": len(plan_.get("conflicts") or [])})
    return done


def _remember(store, rec: dict, touched: list) -> None:
    """Note the current bytes of the file a record will be written to (None when it does not exist yet)."""
    c = store._conn()
    r = c.execute("SELECT path FROM records WHERE ref=?", (rec["ref"],)).fetchone()
    c.close()
    path = store.ws / r["path"] if r else store._path_for({**rec, "id": str(rec["id"])})
    touched.append((path, path.read_bytes() if path.exists() else None))


def _store_blob(store, rec: dict, blobs: dict, touched: list) -> None:
    """Copy the blob that travels with an artifact into the archive (only when its hash matches and it is not there yet)."""
    if rec.get("type") != "artifact" or rec.get("sha256") not in blobs:
        return
    dest = store._blob_path(rec["sha256"])
    if dest.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    records_atomic_bytes(dest, Path(blobs[rec["sha256"]]).read_bytes())
    touched.append((dest, None))


def records_atomic_bytes(path: Path, data: bytes) -> None:
    import os
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _roll_back(store, touched: list) -> None:
    """Put every touched file back as it was, newest first, then rebuild the index from the files."""
    for path, before in reversed(touched):
        if before is None:
            path.unlink(missing_ok=True)
        else:
            records_atomic_bytes(path, before)
    store.reindex()


# ---------- export ----------
EXPORT_TYPES = ["item", "gate", "question", "decision", "note", "artifact", "prompt", "dialogue", "run"]


def export_project(store, slug: str | None = None) -> tuple[dict, list[dict]]:
    """A bundle of one project (the project record and every record that names it) or, with no slug, of everything.
    Records that name no project (decisions, notes, artifacts) belong to the whole-workspace export."""
    if slug:
        recs = [store.project(slug)] + [r for r in store.records_in_project(slug)]
        label = slug
    else:
        recs = store.query("project") + [r for t in EXPORT_TYPES for r in store.query(t)]
        label = "all"
    header = {"pm_format": FORMAT_VERSION, "type": "bundle", "id": f"export-{label}", "source": "pm", "mode": "upsert",
              "generated": now(), "description": f"Export of {'project ' + slug if slug else 'the whole workspace'}"}
    return header, recs


def to_jsonl(header: dict, recs: list[dict]) -> str:
    return "\n".join(json.dumps(r, default=str, ensure_ascii=False) for r in [header, *recs]) + "\n"


def write_dir(header: dict, recs: list[dict], out: Path, store=None) -> Path:
    """Write a bundle directory: bundle.yaml, one file per record, and (given the store) blobs/<sha256> for artifacts."""
    out.mkdir(parents=True, exist_ok=True)
    files, used = [], set()
    for r in recs:
        sub = {"project": "", "item": "items/", "gate": "gates/"}.get(r["type"], f"{r['type']}s/")
        stem = records.slugify(f"{r['source']}-{r['id']}-{r.get('title', '')}", 80)
        name = f"{sub}{stem}.md" if r["type"] != "project" else f"projects/{records.slugify(r['id'], 60)}.md"
        if name in used:  # two records that slug alike never share a file
            name = name[:-3] + f"-{len(used)}.md"
        used.add(name)
        records.atomic_write(out / name, records.dump(r))
        files.append(name)
        if store is not None and r["type"] == "artifact" and store._blob_path(r["sha256"]).exists():
            (out / "blobs").mkdir(exist_ok=True)
            records_atomic_bytes(out / "blobs" / r["sha256"], store._blob_path(r["sha256"]).read_bytes())
    (out / "bundle.yaml").write_text(yaml.safe_dump({**header, "records": files}, sort_keys=False), encoding="utf-8")
    return out


# ---------- unknown major versions and the file-drop inbox ----------
def major_of(rec: dict) -> str:
    return str(rec.get("pm_format", FORMAT_VERSION)).split(".")[0]


def reject(store, name: str, content: bytes, why: str) -> Path:
    """Keep a refused file in workspace/inbox/rejected/ beside `<name>.why.txt` saying why. Nothing is deleted or applied."""
    d = store.ws / "inbox" / "rejected"
    d.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", Path(name).name).lstrip(".")[:100] or "unnamed"
    target, n = d / safe, 1
    while target.exists() or (d / f"{target.name}.why.txt").exists():
        n += 1
        target = d / f"{n}-{safe}"
    records_atomic_bytes(target, content)
    records.atomic_write(d / f"{target.name}.why.txt", why.rstrip() + "\n")
    return target


def quarantine(store, header: dict, recs: list[dict], origin: str = "bundle") -> list[str]:
    """Copy anything with a major version this app does not read into inbox/rejected/ with a note. A bundle whose header has an
    unknown major is kept whole; otherwise each such record is kept on its own. Returns the names written."""
    ours = FORMAT_VERSION.split(".")[0]
    if header and header.get("pm_format") is not None and major_of(header) != ours:
        why = f"pm_format {header.get('pm_format')!r} has an unknown major version; this app reads {ours}.x. Nothing was imported."
        name = origin if origin.endswith((".jsonl", ".json")) else f"{origin}.jsonl"
        return [reject(store, name, to_jsonl(header, recs).encode(), why).name]
    out = []
    for r in recs:
        if r.get("pm_format") is not None and major_of(r) != ours:
            why = f"pm_format {r.get('pm_format')!r} has an unknown major version; this app reads {ours}.x. The record was not imported."
            out.append(reject(store, f"{r.get('source', 'unknown')}-{r.get('id', 'record')}.json", json.dumps(r, default=str).encode(), why).name)
    return out


def scan_inbox(store, actor: Actor) -> dict:
    """The file-drop check: look at what is in workspace/inbox/ and move every file or folder that cannot be read, is not
    a valid record or bundle, or has an unknown major version to rejected/ with a .why.txt. Valid ones stay where they are.
    It never applies anything."""
    store.guard()
    inbox = store.ws / "inbox"
    staged, rejected = [], []
    for entry in sorted(inbox.iterdir()) if inbox.is_dir() else []:
        if entry.name in ("rejected", "plans") or entry.name.startswith("."):
            continue
        why = None
        try:
            if entry.is_symlink():
                why = "symbolic links are not accepted in the inbox"
            elif entry.is_dir():
                header, recs = read_bundle(path=str(entry))
            elif entry.suffix == ".md":
                if entry.stat().st_size > MAX_RECORD_FILE:
                    raise PMError("VALIDATION", "the file is too large")
                header, recs = {}, [records.parse(entry.read_text(encoding="utf-8"))]
            else:
                header, recs = read_bundle(path=str(entry))
            if why is None:
                ours = FORMAT_VERSION.split(".")[0]
                if (header.get("pm_format") is not None and major_of(header) != ours) or any(r.get("pm_format") is not None and major_of(r) != ours for r in recs):
                    why = f"unknown major version; this app reads {ours}.x"
                else:
                    errs = [f"{r.get('ref') or r.get('id')}: {e}" for r in recs for e in validate_record(_normalise(r, header))]
                    why = "; ".join(errs[:5]) or None
        except Exception as exc:  # unreadable, not UTF-8, bad YAML or JSON, escaping paths: all end up in rejected
            why = (str(getattr(exc, "message", None) or exc).splitlines() or [type(exc).__name__])[0][:300]
        if why:
            d = store.ws / "inbox" / "rejected"
            d.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9._-]", "-", entry.name).lstrip(".")[:100] or "unnamed"
            target, n = d / safe, 1
            while target.exists():
                n += 1
                target = d / f"{n}-{safe}"
            entry.rename(target)
            records.atomic_write(d / f"{target.name}.why.txt", why + "\n")
            rejected.append({"name": entry.name, "why": why})
        else:
            staged.append(entry.name)
    store.event(actor, "inbox.scan", None, {"staged": len(staged), "rejected": len(rejected)})
    return {"staged": staged, "rejected": rejected}
