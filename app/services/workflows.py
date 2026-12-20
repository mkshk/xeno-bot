import copy
import json
import re
from pathlib import Path
from typing import Any

from app.core.config import settings

_PLACEHOLDER_RE = re.compile(r"__([A-Z0-9_]+)__")
_FULL_PLACEHOLDER_RE = re.compile(r"^__([A-Z0-9_]+)__$")


class WorkflowError(RuntimeError):
    pass


class WorkflowRenderer:
    """Loads ComfyUI API-format workflow templates and fills placeholders.

    Template values look like "__WIDTH__" (whole-string placeholder, keeps the
    JSON type of the supplied value) or "xeno/__JOB_ID__" (substring, string).
    """

    def __init__(self, workflow_dir: Path | None = None):
        self.workflow_dir = workflow_dir or settings.workflow_dir
        self._cache: dict[str, dict[str, Any]] = {}

    def available(self) -> list[str]:
        return sorted(p.stem for p in self.workflow_dir.glob("*.json"))

    def load(self, name: str) -> dict[str, Any]:
        if name not in self._cache:
            path = self.workflow_dir / f"{name}.json"
            if not path.exists():
                raise WorkflowError(f"Workflow template not found: {name}")
            self._cache[name] = json.loads(path.read_text())
        return copy.deepcopy(self._cache[name])

    def placeholders(self, name: str) -> set[str]:
        text = json.dumps(self.load(name))
        return {m.group(1).lower() for m in _PLACEHOLDER_RE.finditer(text)}

    def render(self, name: str, values: dict[str, Any]) -> dict[str, Any]:
        template = self.load(name)
        normalized = {k.lower(): v for k, v in values.items()}
        missing: set[str] = set()

        def substitute(node: Any) -> Any:
            if isinstance(node, dict):
                return {k: substitute(v) for k, v in node.items()}
            if isinstance(node, list):
                return [substitute(v) for v in node]
            if isinstance(node, str):
                full = _FULL_PLACEHOLDER_RE.match(node)
                if full:
                    key = full.group(1).lower()
                    if key not in normalized or normalized[key] is None:
                        missing.add(key)
                        return node
                    return normalized[key]
                if "__" in node:
                    def repl(match: re.Match[str]) -> str:
                        key = match.group(1).lower()
                        if key not in normalized or normalized[key] is None:
                            missing.add(key)
                            return match.group(0)
                        return str(normalized[key])

                    return _PLACEHOLDER_RE.sub(repl, node)
            return node

        rendered = substitute(template)
        if missing:
            raise WorkflowError(f"Workflow {name} is missing values for: {', '.join(sorted(missing))}")
        return rendered
