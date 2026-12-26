"""Module loader. A module is a directory with module.yaml that adds vocabulary (project types,
stages, task types, prompts) on top of the core. The core never imports a module by name."""

import os
from pathlib import Path

import jsonschema
import yaml

MANIFEST_SCHEMA = {
    "type": "object",
    "required": ["module_format", "id", "title", "version"],
    "properties": {
        "module_format": {"type": "string", "pattern": r"^1\.[0-9]+$"},
        "id": {"type": "string", "pattern": "^[a-z][a-z0-9-]*$"},
        "title": {"type": "string"},
        "version": {"type": "string"},
        "trust": {"enum": ["data-only", "hooks", "scripts"]},
        "provides": {"type": "object"},
    },
}

# The generic project type: lets the app be useful with zero modules installed.
GENERIC_TYPE = {
    "module": None,
    "id": "generic",
    "title": "Generic project",
    "item_kinds": ["task"],
    "stages": [
        {"id": "define", "title": "Define", "gate": "human", "exit": ["Purpose and scope written down"]},
        {"id": "plan", "title": "Plan", "exit": ["Work items listed"]},
        {"id": "do", "title": "Do", "exit": ["Planned items are in review or done"]},
        {"id": "close", "title": "Close", "gate": "human", "exit": ["Outcome reviewed"]},
    ],
}


class Registry:
    def __init__(self, paths: list[Path]):
        self.modules: dict[str, dict] = {}
        self.errors: list[dict] = []
        for base in paths:
            if not base.is_dir():
                continue
            for d in sorted(p for p in base.iterdir() if (p / "module.yaml").is_file()):
                self._load(d)

    def _load(self, d: Path) -> None:
        try:
            man = yaml.safe_load((d / "module.yaml").read_text(encoding="utf-8"))
            jsonschema.validate(man, MANIFEST_SCHEMA)
            if man["id"] in self.modules:
                raise ValueError(f"duplicate module id {man['id']}")
            self.modules[man["id"]] = man
        except Exception as exc:  # a broken module is disabled, never fatal
            self.errors.append({"path": d.name, "error": str(exc).splitlines()[0]})

    def project_types(self) -> list[dict]:
        out = [GENERIC_TYPE]
        for mid, man in self.modules.items():
            for pt in (man.get("provides") or {}).get("project_types", []):
                out.append({**pt, "module": mid, "item_kinds": [f"{mid}:{k}" for k in pt.get("item_kinds", [])]})
        return out

    def get_type(self, module: str | None, ptype: str | None) -> dict:
        for pt in self.project_types():
            if pt["module"] == (module or None) and pt["id"] == (ptype or "generic"):
                return pt
        # unknown module or type: fall back to the generic spine, keep data readable
        return GENERIC_TYPE

    def find_type(self, module: str | None, ptype: str | None) -> dict | None:
        """Exact lookup of a project type; unlike get_type it never falls back, so callers can reject unknown names."""
        return next((pt for pt in self.project_types() if pt["module"] == (module or None) and pt["id"] == ptype), None)

    def methods(self, module: str | None) -> list[dict]:
        """Methods a module offers (empty for the core), read from the manifest with a dict lookup."""
        man = self.modules.get(module or "") or {}
        return list((man.get("provides") or {}).get("methods", []))

    def thinking_tools(self) -> list[dict]:
        """Named, templated checklists or prompts that modules offer for thinking about work (the `thinking_tools` slot).
        Each is {id, title, space?, steps, module}; the core carries only the slot, never the tools."""
        out = []
        for mid, man in self.modules.items():
            for t in (man.get("provides") or {}).get("thinking_tools", []):
                out.append({**t, "module": mid})
        return out

    def thinking_tool(self, tool_id: str) -> dict | None:
        return next((t for t in self.thinking_tools() if t["id"] == tool_id), None)

    def stages(self, project: dict) -> list[dict]:
        return self.get_type(project.get("module"), project.get("project_type")).get("stages", [])

    def summary(self) -> list[dict]:
        return [
            {
                "id": m["id"],
                "title": m["title"],
                "version": m["version"],
                "trust": m.get("trust", "data-only"),
                "description": m.get("description", ""),
                "project_types": [pt["id"] for pt in (m.get("provides") or {}).get("project_types", [])],
                "task_types": [t["id"] for t in (m.get("provides") or {}).get("task_types", [])],
            }
            for m in self.modules.values()
        ]


def default_paths() -> list[Path]:
    raw = os.environ.get("PM_MODULE_PATH")
    if raw:
        return [Path(p) for p in raw.split(os.pathsep) if p]
    here = Path(__file__).resolve()
    return [here.parents[2] / "modules"]  # repo checkout layout: <repo>/src/pm/modules.py
