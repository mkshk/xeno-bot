from typing import Any

from app.backends import BaseBackend, ComfyUIBackend, DiffusersBackend, OllamaBackend
from app.models import ModelBackend, ModelConfig, registry


class ModelGateway:
    def __init__(self):
        self._backends: dict[str, BaseBackend] = {}
        self._backend_classes = {
            ModelBackend.OLLAMA: OllamaBackend,
            ModelBackend.DIFFUSERS: DiffusersBackend,
            ModelBackend.COMFYUI: ComfyUIBackend,
        }

    def get_backend(self, model_id: str) -> BaseBackend:
        if model_id not in self._backends:
            model_config = registry.get_model(model_id)
            if not model_config:
                raise ValueError(f"Model not found in registry: {model_id}")

            backend_class = self._backend_classes.get(model_config.backend)
            if not backend_class:
                raise ValueError(f"Unsupported backend: {model_config.backend}")

            self._backends[model_id] = backend_class(model_config.model_dump())

        return self._backends[model_id]

    async def generate_text(self, model_id: str, prompt: str, **kwargs) -> dict[str, Any]:
        backend = self.get_backend(model_id)
        return await backend.generate(prompt=prompt, **kwargs)

    async def analyze_image(self, model_id: str, image_bytes: bytes, prompt: str, **kwargs) -> dict[str, Any]:
        backend = self.get_backend(model_id)
        return await backend.generate(prompt=prompt, images=[image_bytes], **kwargs)

    async def generate_embedding(self, model_id: str, text: str) -> list[float]:
        backend = self.get_backend(model_id)
        if isinstance(backend, OllamaBackend):
            return await backend.generate_embedding(text)
        raise ValueError(f"Embedding generation not supported for model: {model_id}")

    async def generate_image(
        self,
        model_id: str,
        prompt: str,
        steps: int = 20,
        width: int = 512,
        height: int = 512,
        guidance_scale: float = 7.5,
        **kwargs,
    ) -> dict[str, Any]:
        backend = self.get_backend(model_id)
        return await backend.generate(
            prompt=prompt,
            steps=steps,
            width=width,
            height=height,
            guidance_scale=guidance_scale,
            **kwargs,
        )

    async def generate_video(
        self,
        model_id: str,
        prompt: str,
        frames: int = 17,
        fps: int = 16,
        width: int = 480,
        height: int = 272,
        **kwargs,
    ) -> dict[str, Any]:
        backend = self.get_backend(model_id)
        return await backend.generate(
            prompt=prompt,
            frames=frames,
            fps=fps,
            width=width,
            height=height,
            **kwargs,
        )

    async def load_model(self, model_id: str) -> None:
        backend = self.get_backend(model_id)
        await backend.load()

    async def unload_model(self, model_id: str) -> None:
        if model_id in self._backends:
            await self._backends[model_id].unload()
            del self._backends[model_id]

    async def unload_all(self) -> None:
        for model_id in list(self._backends.keys()):
            await self.unload_model(model_id)


gateway = ModelGateway()
