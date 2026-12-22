"""Keep Ollama models resident on the GPU so chats never start cold.

Loads (not inference) are what made the first reply slow: a model has to be read
from disk and uploaded to VRAM before the first token. The warmer preloads the
models a chat will need while the GPU is otherwise idle:

* at startup: the default chat model and the default embedding model (every
  chat message runs a memory search through the embedding model);
* after a ComfyUI job: whatever Ollama had loaded before the job freed the GPU;
* when the user picks a model in the UI, before they hit send.

Warm-ups never take the GPU lock (a chat must not get "GPU busy" because of a
preload); instead they skip while any GPU task holds it, and generation jobs
wait for an in-flight warm-up to finish before freeing the GPU for ComfyUI.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from app.core.config import settings
from app.models.registry import ModelRegistry, ModelSpec
from app.services.gpu_scheduler import GpuScheduler
from app.services.ollama_client import OllamaClient

logger = logging.getLogger(__name__)


class ModelWarmer:
    def __init__(
        self,
        ollama: OllamaClient,
        registry: ModelRegistry,
        scheduler: GpuScheduler,
        enabled: bool | None = None,
    ):
        self.ollama = ollama
        self.registry = registry
        self.scheduler = scheduler
        self.enabled = settings.ollama_warmup if enabled is None else enabled
        self._task: asyncio.Task | None = None
        self._pending: list[tuple[str, bool]] = []

    # -- targets ---------------------------------------------------------
    def _ollama_spec(self, capability: str, model_id: str | None = None) -> ModelSpec | None:
        if model_id:
            spec = self.registry.get(model_id)
        else:
            try:
                spec = self.registry.default(capability)
            except KeyError:
                spec = None
        if spec is None or spec.backend != "ollama":
            return None
        return spec

    def default_targets(self) -> list[tuple[str, bool]]:
        """(ollama tag, is_embedding) for the default chat and embedding models."""
        targets: list[tuple[str, bool]] = []
        for capability in ("embeddings", "chat"):
            spec = self._ollama_spec(capability)
            if spec is not None:
                targets.append((spec.model or spec.id, capability == "embeddings"))
        return targets

    def targets_for(self, model_id: str) -> list[tuple[str, bool]]:
        """The embedding model first (small, used by every chat), then the requested model."""
        spec = self._ollama_spec("", model_id)
        if spec is None or spec.capability not in ("chat", "vision", "embeddings"):
            return []
        targets = [t for t in self.default_targets() if t[1]]
        tag = (spec.model or spec.id, spec.capability == "embeddings")
        if tag not in targets:
            targets.append(tag)
        return targets

    def targets_from_tags(self, tags: Iterable[str]) -> list[tuple[str, bool]]:
        """Map Ollama tags (from /api/ps) back to (tag, is_embedding) using the registry."""
        embedding_tags = {
            spec.model or spec.id for spec in self.registry.list() if spec.capability == "embeddings"
        }
        found = [(tag, tag in embedding_tags) for tag in tags]
        # Embedding first: it is small and must not evict the chat model.
        return sorted(found, key=lambda t: not t[1])

    # -- scheduling ------------------------------------------------------
    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def warm(self, targets: list[tuple[str, bool]] | None = None, reason: str = "") -> bool:
        """Start preloading in the background. Returns False when disabled or nothing to do."""
        if not self.enabled:
            return False
        targets = list(targets if targets is not None else self.default_targets())
        if not targets:
            return False
        if self.busy:
            # Coalesce: the running warm-up picks these up when it finishes.
            for target in targets:
                if target not in self._pending:
                    self._pending.append(target)
            return True
        self._task = asyncio.create_task(self._run(targets, reason))
        return True

    async def quiesce(self, timeout_s: float = 120.0) -> None:
        """Wait for an in-flight warm-up so it cannot reload a model after an unload."""
        self._pending.clear()
        task = self._task
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - warm-up errors are logged in _run
            pass

    async def stop(self) -> None:
        self._pending.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _gpu_taken(self) -> bool:
        try:
            status = await self.scheduler.status()
        except Exception:  # noqa: BLE001 - DB hiccup: do not warm blindly
            return True
        return bool(status.get("locked"))

    async def _run(self, targets: list[tuple[str, bool]], reason: str) -> None:
        queue = list(targets)
        while queue:
            tag, embedding = queue.pop(0)
            if await self._gpu_taken():
                logger.info("Skipping warm-up of %s (%s): GPU is busy", tag, reason or "warm")
                break
            try:
                await self.ollama.preload(tag, embedding=embedding)
                logger.info("Warmed %s (%s)", tag, reason or "warm")
            except Exception as exc:  # noqa: BLE001 - a missing model must not break anything
                logger.warning("Warm-up of %s failed: %s", tag, exc)
            if not queue and self._pending:
                queue, self._pending = self._pending, []
