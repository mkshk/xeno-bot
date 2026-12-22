"""Keep Ollama models resident on the GPU and their prompt caches warm.

Two kinds of cold start make a reply slow, and both are avoided here while the
GPU is otherwise idle:

1. Model loads: the model has to be read from disk into VRAM. The warmer
   preloads the default chat + embedding models at startup (every chat message
   runs a memory search through the embedding model), the model picked in the
   UI before the user hits send, and whatever a ComfyUI job evicted.
2. Prompt (KV) cache misses: Ollama reuses the KV of the longest exact prefix
   it has seen, but that cache dies with the model. After a (re)load the warmer
   replays the prefix of conversations active within PROMPT_CACHE_TTL_S
   (num_predict=1), so the next message only processes the new turn. Opening a
   conversation in the UI primes it explicitly.

Warm-ups never take the GPU lock (a chat must not get "GPU busy" because of a
preload); they skip while any GPU task holds it, and generation jobs wait for
an in-flight warm-up to finish before freeing the GPU for ComfyUI.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.registry import ModelRegistry, ModelSpec, num_ctx, think_flag
from app.services.gpu_scheduler import GpuScheduler
from app.services.ollama_client import OllamaClient

logger = logging.getLogger(__name__)


@dataclass
class WarmTask:
    """Load `tag` (embedding or generative) or, with `messages`, rebuild its prompt cache."""

    tag: str
    embedding: bool = False
    num_ctx: Optional[int] = None
    messages: Optional[list[dict[str, Any]]] = field(default=None, compare=False, repr=False)
    think: Optional[bool] = field(default=None, compare=False)
    label: str = ""  # identifies a prime (e.g. "conv:<id>") so duplicates coalesce

    @property
    def key(self) -> tuple[str, bool, str]:
        return (self.tag, self.embedding, self.label)


class ModelWarmer:
    def __init__(
        self,
        ollama: OllamaClient,
        registry: ModelRegistry,
        scheduler: GpuScheduler,
        enabled: bool | None = None,
        session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    ):
        self.ollama = ollama
        self.registry = registry
        self.scheduler = scheduler
        self.session_factory = session_factory
        self.enabled = settings.ollama_warmup if enabled is None else enabled
        self._task: asyncio.Task | None = None
        self._pending: list[WarmTask] = []
        self.primed = 0  # prompt-cache primes completed (observability)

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

    def _load_task(self, spec: ModelSpec) -> WarmTask:
        embedding = spec.capability == "embeddings"
        return WarmTask(spec.model or spec.id, embedding=embedding, num_ctx=None if embedding else num_ctx(spec))

    def spec_for_tag(self, tag: str) -> ModelSpec | None:
        for spec in self.registry.list():
            if spec.backend == "ollama" and (spec.model or spec.id) == tag:
                return spec
        return None

    def default_targets(self) -> list[WarmTask]:
        """The default chat model, then the default embedding model.

        Order matters: Ollama sizes a new model pessimistically (e.g. a vision
        projector's worst case) and evicts what is already resident if the
        estimate does not fit. Loading the big model first and the 1 GB
        embedding model second keeps both on the GPU.
        """
        targets: list[WarmTask] = []
        for capability in ("chat", "embeddings"):
            spec = self._ollama_spec(capability)
            if spec is not None:
                targets.append(self._load_task(spec))
        return targets

    def targets_for(self, model_id: str) -> list[WarmTask]:
        """The requested model, then the embedding model every chat uses (see default_targets)."""
        spec = self._ollama_spec("", model_id)
        if spec is None or spec.capability not in ("chat", "vision", "embeddings"):
            return []
        task = self._load_task(spec)
        return [task] + [t for t in self.default_targets() if t.embedding and t != task]

    def targets_from_tags(self, tags: Iterable[str]) -> list[WarmTask]:
        """Map Ollama tags (from /api/ps) back to load tasks; embedding last."""
        found: list[WarmTask] = []
        for tag in tags:
            spec = self.spec_for_tag(tag)
            found.append(self._load_task(spec) if spec else WarmTask(tag))
        return sorted(found, key=lambda t: t.embedding)

    def prime_task(self, spec: ModelSpec, messages: list[dict[str, Any]], label: str) -> WarmTask:
        return WarmTask(
            spec.model or spec.id,
            num_ctx=num_ctx(spec),
            messages=messages,
            think=think_flag(spec, None),
            label=label,
        )

    def chat_spec(self, model_id: str | None) -> ModelSpec | None:
        """The Ollama chat model a conversation runs on (its last reply's model, else the default)."""
        spec = self._ollama_spec("chat", model_id) if model_id else None
        if spec is None or spec.capability != "chat":
            spec = self._ollama_spec("chat")
        return spec

    async def conversation_prime(self, conversation_id: UUID, model_id: str | None = None) -> WarmTask | None:
        """A prime task for one conversation, built exactly like its next chat request."""
        if self.session_factory is None:
            return None
        from app.db.models import Message
        from app.services.chat_context import prefix_for_cache

        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    select(Message).where(Message.conversation_id == conversation_id).order_by(Message.created_at)
                )
            ).scalars().all()
        if not rows:
            return None
        if model_id is None:
            model_id = next((r.model_id for r in reversed(rows) if r.role == "assistant" and r.model_id), None)
        spec = self.chat_spec(model_id)
        if spec is None:
            return None
        messages = prefix_for_cache(rows, num_ctx(spec))
        if len(messages) < 2:
            return None  # nothing beyond the system prompt worth priming
        return self.prime_task(spec, messages, label=f"conv:{conversation_id}")

    async def recent_primes(self, ttl_s: int | None = None, limit: int | None = None) -> list[WarmTask]:
        """Primes for conversations updated within the TTL, newest first.

        Only conversations on the same model as the newest one: priming another
        model would evict it (Ollama keeps one chat model in VRAM). Older
        prompts stay reachable through llama.cpp's RAM prompt cache.
        """
        if self.session_factory is None:
            return []
        from app.db.models import Conversation

        ttl_s = settings.prompt_cache_ttl_s if ttl_s is None else ttl_s
        limit = settings.prompt_cache_prime_max if limit is None else limit
        if ttl_s <= 0 or limit <= 0:
            return []
        since = datetime.now(timezone.utc) - timedelta(seconds=ttl_s)
        async with self.session_factory() as session:
            conv_ids = (
                await session.execute(
                    select(Conversation.id)
                    .where(Conversation.updated_at >= since)
                    .order_by(Conversation.updated_at.desc())
                    .limit(limit * 3)
                )
            ).scalars().all()
        primes: list[WarmTask] = []
        for conv_id in conv_ids:
            task = await self.conversation_prime(conv_id)
            if task is None or (primes and task.tag != primes[0].tag):
                continue
            primes.append(task)
            if len(primes) >= limit:
                break
        # Prime the newest last: it then owns the model's live slot, the others
        # are moved to the RAM prompt cache.
        return list(reversed(primes))

    async def warm_with_primes(self, base: list[WarmTask], reason: str) -> bool:
        """Load `base` models, then re-prime recent conversations (their chat model is loaded first)."""
        try:
            primes = await self.recent_primes()
        except Exception as exc:  # noqa: BLE001 - priming is best effort
            logger.warning("Could not list conversations to prime: %s", exc)
            primes = []
        tasks = list(base)
        if primes:
            embeds = [t for t in tasks if t.embedding]
            spec = self.spec_for_tag(primes[0].tag)
            model = [self._load_task(spec)] if spec else []
            tasks = model + embeds + primes
        return self.warm(tasks, reason=reason)

    # -- scheduling ------------------------------------------------------
    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def warm(self, targets: list[WarmTask] | None = None, reason: str = "") -> bool:
        """Start warming in the background. Returns False when disabled or nothing to do."""
        if not self.enabled:
            return False
        targets = list(targets if targets is not None else self.default_targets())
        if not targets:
            return False
        if self.busy:
            # Coalesce: the running warm-up picks these up when it finishes.
            keys = {t.key for t in self._pending}
            for target in targets:
                if target.key not in keys:
                    self._pending.append(target)
                    keys.add(target.key)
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

    async def _execute(self, task: WarmTask) -> None:
        if task.messages:
            await self.ollama.chat(
                task.tag,
                task.messages,
                options={"num_predict": 1, "num_ctx": task.num_ctx} if task.num_ctx else {"num_predict": 1},
                think=task.think,
            )
            self.primed += 1
        else:
            await self.ollama.preload(task.tag, embedding=task.embedding, num_ctx=task.num_ctx)

    async def _run(self, targets: list[WarmTask], reason: str) -> None:
        queue = list(targets)
        while queue:
            task = queue.pop(0)
            what = f"{task.tag} prompt cache ({task.label})" if task.messages else task.tag
            if await self._gpu_taken():
                logger.info("Skipping warm-up of %s (%s): GPU is busy", what, reason or "warm")
                break
            try:
                await self._execute(task)
                logger.info("Warmed %s (%s)", what, reason or "warm")
            except Exception as exc:  # noqa: BLE001 - a missing model must not break anything
                logger.warning("Warm-up of %s failed: %s", what, exc)
            if not queue and self._pending:
                queue, self._pending = self._pending, []
