from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field


class ModelSpec(BaseModel):
    id: str
    name: str
    capability: str
    backend: str
    model: Optional[str] = None
    description: str = ""
    default: bool = False
    fallback: Optional[str] = None
    dimension: Optional[int] = None
    # Context window (num_ctx) sent to Ollama with every request for this tag.
    context: Optional[int] = None
    tools: bool = False
    # Reasoning ("thinking") support as served by Ollama:
    #   none     - model cannot think; never send the flag
    #   optional - hybrid model; off unless the user asks (fast replies by default)
    #   always   - reasoning model; thinks on every request
    thinking: Literal["none", "optional", "always"] = "none"
    workflow: Optional[str] = None
    img2img_workflow: Optional[str] = None
    supports_t2i: bool = False
    supports_i2i: bool = False
    supports_t2v: bool = False
    supports_i2v: bool = False
    files: dict[str, str] = Field(default_factory=dict)
    defaults: dict[str, Any] = Field(default_factory=dict)


DEFAULT_NUM_CTX = 4096


def num_ctx(spec: "ModelSpec") -> int:
    """The context window to request; constant per Ollama tag so it never forces a reload."""
    return int(spec.context or DEFAULT_NUM_CTX)


def think_flag(spec: "ModelSpec", requested: Optional[bool] = None) -> Optional[bool]:
    """Value for Ollama's `think` field, or None to leave it out."""
    if spec.thinking == "always":
        return True
    if spec.thinking == "optional":
        return bool(requested)
    return None


class ModelRegistry:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self._models: dict[str, ModelSpec] = {}
        self.reload()

    def reload(self) -> None:
        data = yaml.safe_load(self.config_path.read_text())
        self._models = {entry["id"]: ModelSpec(**entry) for entry in data.get("models", [])}

    def get(self, model_id: str) -> Optional[ModelSpec]:
        return self._models.get(model_id)

    def require(self, model_id: str) -> ModelSpec:
        spec = self._models.get(model_id)
        if spec is None:
            raise KeyError(f"Unknown model id: {model_id}")
        return spec

    def list(self, capability: Optional[str] = None) -> list[ModelSpec]:
        specs = list(self._models.values())
        if capability:
            specs = [m for m in specs if m.capability == capability]
        return specs

    def default(self, capability: str) -> ModelSpec:
        candidates = [m for m in self.list(capability) if m.default]
        if candidates:
            return candidates[0]
        models = self.list(capability)
        if not models:
            raise KeyError(f"No models registered for capability: {capability}")
        return models[0]

    def resolve_chain(self, capability: str, model_id: Optional[str]) -> list[ModelSpec]:
        """Primary model then its configured fallback, then capability default."""
        chain: list[ModelSpec] = []
        if model_id:
            spec = self.require(model_id)
            chain.append(spec)
        else:
            chain.append(self.default(capability))
        seen = {chain[0].id}
        if chain[0].fallback and chain[0].fallback not in seen:
            fb = self.get(chain[0].fallback)
            if fb is not None:
                chain.append(fb)
                seen.add(fb.id)
        default = self.default(capability)
        if default.id not in seen:
            chain.append(default)
        return chain


@lru_cache
def get_registry(config_path: str | None = None) -> ModelRegistry:
    if config_path is None:
        from app.core.config import settings

        config_path = str(settings.models_config_path)
    return ModelRegistry(Path(config_path))
