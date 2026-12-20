from enum import Enum
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field


class ModelCapability(str, Enum):
    CHAT = "chat"
    VISION = "vision"
    EMBEDDINGS = "embeddings"
    IMAGE_GENERATION = "image_generation"
    VIDEO_GENERATION = "video_generation"


class ModelBackend(str, Enum):
    OLLAMA = "ollama"
    DIFFUSERS = "diffusers"
    COMFYUI = "comfyui"


class ModelConfig(BaseModel):
    id: str
    display_name: str
    capability: ModelCapability
    backend: ModelBackend
    model_type: str
    precision: str
    device: str
    vram_requirement_mb: int
    ram_requirement_mb: int
    parameters: dict[str, Any] = Field(default_factory=dict)
    available: bool = True
    note: Optional[str] = None


class ModelRegistry:
    def __init__(self, config_path: Optional[Path] = None):
        if config_path is None:
            config_path = Path(__file__).resolve().parents[2] / "config" / "models.yaml"

        self.config_path = config_path
        self._models: dict[str, ModelConfig] = {}
        self._load_models()

    def _load_models(self):
        if not self.config_path.exists():
            raise FileNotFoundError(f"Model config not found: {self.config_path}")

        with open(self.config_path) as f:
            config = yaml.safe_load(f)

        for model_id, model_data in config.get("models", {}).items():
            self._models[model_id] = ModelConfig(**model_data)

    def get_model(self, model_id: str) -> Optional[ModelConfig]:
        return self._models.get(model_id)

    def get_models_by_capability(self, capability: ModelCapability) -> list[ModelConfig]:
        return [m for m in self._models.values() if m.capability == capability and m.available]

    def get_available_models(self) -> list[ModelConfig]:
        return [m for m in self._models.values() if m.available]

    def list_models(self) -> list[ModelConfig]:
        return list(self._models.values())

    def reload(self):
        self._models.clear()
        self._load_models()


registry = ModelRegistry()
