"""Interchange format: validation, bundle reading, dry-run planning, apply, export.

Records are Markdown with front matter (or the same fields as JSON). See docs/interchange.md.
"""

import json
from importlib import resources
from pathlib import Path

import jsonschema
import yaml

from . import FORMAT_VERSION, records
from .errors import Actor, PMError
from .store import now

_SCHEMA_CACHE: dict[str, dict] = {}
TYPES = ["project", "item", "gate", "question", "decision", "note", "artifact", "prompt", "dialogue", "run", "bundle"]
# Fields the local app owns; an import never overwrites them.
LOCAL_ONLY = {"ready", "imported", "x-pm", "ref", "created", "updated"}


def schema(name: str) -> dict:
    if name not in _SCHEMA_CACHE:
        _SCHEMA_CACHE[name] = json.loads(resources.files("pm.schemas").joinpath(f"{name}.json").read_text("utf-8"))
    return _SCHEMA_CACHE[name]


def schema_names() -> list[str]:
    return ["envelope", "item", "project", "gate"]


def validate_record(rec: dict) -> list[str]:
    """Return a list of human-readable errors (empty means valid)."""
    errs: list[str] = []
    fm = {k: v for k, v in rec.items() if k != "body"}
    major = str(fm.get("pm_format", "")).split(".")[0]
    if major != FORMAT_VERSION.split(".")[0]:
        return [f"pm_format {fm.get('pm_format')!r} has an unknown major version; this app reads {FORMAT_VERSION.split('.')[0]}.x"]
    fm = {k: (str(v) if k == "id" else v) for k, v in fm.items()}
    for name in ("envelope", fm.get("type") if fm.get("type") in schema_names() else None):
        if not name:
            continue
        for e in jsonschema.Draft202012Validator(schema(name)).iter_errors(fm):
            errs.append(f"{'/'.join(str(p) for p in e.absolute_path) or '(record)'}: {e.message}")
    return errs


def example(rtype: str) -> dict:
    base = {"pm_format": FORMAT_VERSION, "type": rtype, "id": "example-1", "source": "pm", "created": "2026-01-01", "updated": "2026-01-01"}
    extra = {
        "item": {"title": "Write the importer", "project": "example-project", "kind": "task", "status": "backlog",
                 "priority": "P2", "ready": False, "estimate": {"unit": "tokens", "value": 10000}, "body": "## Goal\nExample."},
        "project": {"id": "example-project", "title": "Example project", "slug": "example-project", "status": "active",
                    "module": None, "project_type": "generic", "autonomy": "propose"},
        "gate": {"title": "Review the plan", "project": "example-project", "status": "pending"},
    }.get(rtype, {"title": "Example"})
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
        text = p.read_text(encoding="utf-8")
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
    header = next((r for r in recs if r.get("type") == "bundle"), {})
    return header, [r for r in recs if r.get("type") != "bundle"]


def _read_dir(d: Path) -> tuple[dict, list[dict]]:
    man = d / "bundle.yaml"
    if not man.exists():
        raise PMError("VALIDATION", f"{d} has no bundle.yaml.")
    header = yaml.safe_load(man.read_text(encoding="utf-8")) or {}
    recs = []
    root = d.resolve()
    for name in header.get("records", []):
        f = (d / name).resolve()
        if root not in f.parents:  # reject path traversal and symlink escapes
            raise PMError("VALIDATION", f"Record path {name} escapes the bundle directory.")
        if not f.is_file():
            raise PMError("VALIDATION", f"Listed record {name} does not exist.")
        rec = records.parse(f.read_text(encoding="utf-8"))
        recs.append(rec)
    return header, recs


# ---------- planning and applying ----------
def _normalise(rec: dict, header: dict) -> dict:
    r = dict(rec)
    r.setdefault("pm_format", FORMAT_VERSION)
    r.setdefault("source", header.get("source", "pm"))
    r["id"] = str(r.get("id", ""))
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


def plan(store, recs: list[dict], header: dict | None = None, mode: str = "upsert") -> dict:
    header = header or {}
    mode = header.get("mode", mode)
    ops, errors, seen = [], [], set()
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
            ops.append({"action": "create", "ref": rec["ref"], "type": rec["type"], "record": rec})
        else:
            merged = {**existing, **{k: v for k, v in rec.items() if k not in LOCAL_ONLY}}
            if mode == "create-only" or _cmp(merged) == _cmp(existing):
                ops.append({"action": "skip", "ref": existing["ref"], "type": rec["type"], "record": existing})
            else:
                changed = sorted(k for k in _cmp(merged) if _cmp(merged).get(k) != _cmp(existing).get(k))
                ops.append({"action": "update", "ref": existing["ref"], "type": rec["type"], "record": merged, "changed": changed})
    counts = {a: sum(1 for o in ops if o["action"] == a) for a in ("create", "update", "skip")}
    counts["invalid"] = len(errors)
    return {"counts": counts, "operations": [{k: v for k, v in o.items() if k != "record"} for o in ops],
            "errors": errors, "_ops": ops}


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


def apply(store, plan_: dict, actor: Actor, bundle_id: str = "adhoc") -> dict:
    """Apply a plan. All or nothing at the validation level: any invalid record aborts the apply."""
    actor.require_human("Applying an import", "Run a dry run, then apply as a human: the Import page, or pm import ... --apply --as-human")
    if plan_["errors"]:
        raise PMError("VALIDATION", f"{len(plan_['errors'])} record(s) failed validation; nothing was applied.", details=plan_["errors"][:20])
    order = {"project": 0}
    done = {"create": 0, "update": 0, "skip": 0}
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
        store.save(rec, actor, f"import.{op['action']}", bundle_id)
    return done


# ---------- export ----------
def export_project(store, slug: str) -> tuple[dict, list[dict]]:
    p = store.project(slug)
    recs = [p] + store.query("item", project=slug) + store.gates(slug)
    header = {"pm_format": FORMAT_VERSION, "type": "bundle", "id": f"export-{slug}", "source": "pm", "mode": "upsert",
              "generated": now(),
              "description": f"Export of project {slug}"}
    return header, recs


def to_jsonl(header: dict, recs: list[dict]) -> str:
    return "\n".join(json.dumps(r, default=str, ensure_ascii=False) for r in [header, *recs]) + "\n"


def write_dir(header: dict, recs: list[dict], out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    files = []
    for r in recs:
        sub = {"project": "", "item": "items/", "gate": "gates/"}.get(r["type"], f"{r['type']}s/")
        name = f"{sub}{r['source']}-{r['id']}-{records.slugify(r.get('title', ''), 30)}.md" if r["type"] != "project" else "project.md"
        records.atomic_write(out / name, records.dump(r))
        files.append(name)
    (out / "bundle.yaml").write_text(yaml.safe_dump({**header, "records": files}, sort_keys=False), encoding="utf-8")
    return out
