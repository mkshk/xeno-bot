from pathlib import Path
from typing import Any
from uuid import uuid4

import torch
from diffusers import StableDiffusionPipeline

from app.backends.base import BaseBackend
from app.core.config import settings


class DiffusersBackend(BaseBackend):
    def __init__(self, model_config: dict[str, Any]):
        super().__init__(model_config)
        self.model_path = self.model_id
        self.output_dir = settings.generated_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._pipeline = None
        self._loaded = False

    async def generate(self, **kwargs) -> dict[str, Any]:
        prompt = kwargs.get("prompt")
        steps = kwargs.get("steps", 20)
        width = kwargs.get("width", 512)
        height = kwargs.get("height", 512)
        guidance_scale = kwargs.get("guidance_scale", 7.5)

        if not prompt or not prompt.strip():
            raise ValueError("Prompt cannot be empty.")

        if not 1 <= steps <= 50:
            raise ValueError("Steps must be between 1 and 50.")

        if not (256 <= width <= 512 and 256 <= height <= 512):
            raise ValueError("Width and height must be between 256 and 512.")

        if width % 8 != 0 or height % 8 != 0:
            raise ValueError("Width and height must be divisible by 8.")

        pipeline = await self._get_pipeline()

        image = pipeline(
            prompt=prompt,
            height=height,
            width=width,
            num_inference_steps=steps,
            guidance_scale=guidance_scale,
        ).images[0]

        filename = f"{uuid4().hex}.png"
        output_path = self.output_dir / filename

        image.save(output_path)

        return {
            "filename": filename,
            "path": str(output_path),
            "width": width,
            "height": height,
            "prompt": prompt,
        }

    async def _get_pipeline(self):
        if self._pipeline is None:
            await self.load()
        return self._pipeline

    async def load(self) -> None:
        if self._loaded:
            return

        print(f"Loading Diffusers pipeline: {self.model_path}")

        self._pipeline = StableDiffusionPipeline.from_pretrained(
            self.model_path,
            dtype=torch.float16,
            use_safetensors=True,
        )

        self._pipeline.enable_attention_slicing()
        self._pipeline.enable_model_cpu_offload()

        self._loaded = True
        print(f"Diffusers pipeline loaded: {self.model_path}")

    async def unload(self) -> None:
        if self._pipeline is not None:
            del self._pipeline
            self._pipeline = None
            torch.cuda.empty_cache()
        self._loaded = False

    def is_loaded(self) -> bool:
        return self._loaded
