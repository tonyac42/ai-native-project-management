"""Markdown-with-YAML-front-matter records: parse, dump, atomic write, content hashing."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import yaml


MAX_FRONT_MATTER = 256 * 1024  # bytes of YAML a record may carry in front matter


class _Loader(yaml.SafeLoader):
    """YAML loader that keeps dates as strings and never reads 0042 as an octal number. It refuses aliases
    (`*name`), so a small file cannot expand into a huge structure (the "billion laughs" attack)."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.events.AliasEvent):
            raise yaml.YAMLError("YAML aliases are not allowed in records")
        return super().compose_node(parent, index)


_Loader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag not in ("tag:yaml.org,2002:timestamp", "tag:yaml.org,2002:int")]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver("tag:yaml.org,2002:int", re.compile(r"^(?:0|-?[1-9][0-9]*)$"), list("-0123456789"))

_FM = re.compile(r"\A---\s*\n(.*?)\n---[ \t]*\n?(.*)\Z", re.S)


def canonical_body(body) -> str:
    """The one stored form of a body: no leading blank lines and no trailing whitespace. A file round trip gives exactly this,
    so the index, the file and an incoming import compare equal."""
    return (body or "").lstrip("\n").rstrip()


def parse(text: str) -> dict:
    """Parse a record file into a dict: front matter keys plus 'body'."""
    m = _FM.match(text)
    if not m:
        return {"body": text}
    if len(m.group(1)) > MAX_FRONT_MATTER:
        raise ValueError("front matter is too large")
    fm = yaml.load(m.group(1), Loader=_Loader) or {}
    if not isinstance(fm, dict):
        raise ValueError("front matter must be a mapping")
    fm["body"] = canonical_body(m.group(2))
    return fm


def dump(rec: dict) -> str:
    """Render a record dict as Markdown with front matter (body last)."""
    fm = {k: v for k, v in rec.items() if k != "body"}
    head = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True, default_flow_style=False).rstrip()
    body = rec.get("body") or ""
    return f"---\n{head}\n---\n\n{body.rstrip()}\n" if body.strip() else f"---\n{head}\n---\n"


def atomic_write(path: Path, text: str) -> None:
    """Write via a temp file and rename so a crash never leaves a partial record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def content_hash(rec: dict) -> str:
    return hashlib.sha256(json.dumps(rec, sort_keys=True, default=str).encode()).hexdigest()


def slugify(text: str, limit: int = 50) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return (s[:limit].strip("-")) or "untitled"


def ref_of(rec: dict) -> str:
    """Compute '<namespace>:<type>/<id>' for a record."""
    return rec.get("ref") or f"{rec.get('source', 'pm')}:{rec['type']}/{rec['id']}"
