import base64
from typing import Any

import httpx

from app.backends.base import BaseBackend
from app.core.config import settings


class OllamaBackend(BaseBackend):
    def __init__(self, model_config: dict[str, Any]):
        super().__init__(model_config)
        self.base_url = settings.ollama_base_url
        self._loaded = True

    async def generate(self, **kwargs) -> dict[str, Any]:
        prompt = kwargs.get("prompt")
        images = kwargs.get("images")

        if images:
            return await self._generate_with_images(prompt, images, kwargs)
        return await self._generate_text(prompt, kwargs)

    async def _generate_text(self, prompt: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/api/generate"

        payload = {
            "model": self.model_id,
            "prompt": prompt,
            "stream": False,
            **{k: v for k, v in kwargs.items() if k not in ["prompt", "images"]},
        }

        async with httpx.AsyncClient(timeout=300.0) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            return response.json()

    async def _generate_with_images(
        self, prompt: str, images: list[bytes], kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        url = f"{self.base_url}/api/generate"

        encoded_images = [base64.b64encode(img).decode("utf-8") for img in images]

        payload = {
            "model": self.model_id,
            "prompt": prompt,
            "images": encoded_images,
            "stream": False,
            **{k: v for k, v in kwargs.items() if k not in ["prompt", "images"]},
        }

        async with httpx.AsyncClient(timeout=300.0) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            return response.json()

    async def generate_embedding(self, text: str) -> list[float]:
        url = f"{self.base_url}/api/embeddings"

        payload = {
            "model": self.model_id,
            "prompt": text,
        }

        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()

            result = response.json()
            return result["embedding"]

    async def load(self) -> None:
        self._loaded = True

    async def unload(self) -> None:
        self._loaded = False

    def is_loaded(self) -> bool:
        return self._loaded
