import string
from functools import lru_cache
from pathlib import Path

from app.core.config import settings


class PromptError(KeyError):
    pass


@lru_cache
def _load(path_str: str) -> str:
    path = Path(path_str)
    if not path.exists():
        raise PromptError(f"Prompt template not found: {path.name}")
    return path.read_text(encoding="utf-8")


def get_prompt(name: str) -> str:
    path = settings.prompt_dir / f"{name}.md"
    return _load(str(path))


def render_prompt(name: str, **values: object) -> str:
    template = string.Template(get_prompt(name))
    return template.safe_substitute({k: "" if v is None else str(v) for k, v in values.items()})
