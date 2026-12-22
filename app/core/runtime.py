import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.tools import ToolExecutor
from app.core.config import settings
from app.models.registry import ModelRegistry, get_registry
from app.services.agent_service import AgentService
from app.services.comfyui import ComfyUIClient
from app.services.embeddings import EmbeddingService
from app.services.generation import GenerationService
from app.services.gpu_monitor import GpuMonitor, get_gpu_monitor
from app.services.gpu_scheduler import GpuScheduler
from app.services.llm import LLMService
from app.services.ocr_client import OcrClient
from app.services.ollama_client import OllamaClient
from app.services.rate_limit import RateLimiter
from app.services.storage import ObjectStorage, get_storage
from app.services.warmup import ModelWarmer
from app.services.workflows import WorkflowRenderer

logger = logging.getLogger(__name__)


@dataclass
class Runtime:
    session_factory: async_sessionmaker[AsyncSession]
    registry: ModelRegistry
    ollama: OllamaClient
    embedder: EmbeddingService
    storage: ObjectStorage
    comfyui: ComfyUIClient
    ocr: OcrClient
    scheduler: GpuScheduler
    llm: LLMService
    generation: GenerationService
    executor: ToolExecutor
    agent: AgentService
    workflows: WorkflowRenderer
    rate_limiter: RateLimiter
    warmer: ModelWarmer
    background_tasks: set[asyncio.Task] = field(default_factory=set)

    def spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    async def shutdown(self) -> None:
        await self.warmer.stop()
        await self.generation.shutdown()
        for task in list(self.background_tasks):
            task.cancel()
        if self.background_tasks:
            await asyncio.gather(*list(self.background_tasks), return_exceptions=True)
        self.background_tasks.clear()


def build_runtime(
    session_factory: async_sessionmaker[AsyncSession],
    registry: ModelRegistry | None = None,
    ollama: OllamaClient | None = None,
    storage: ObjectStorage | None = None,
    comfyui: ComfyUIClient | None = None,
    ocr: OcrClient | None = None,
    monitor: GpuMonitor | None = None,
    workflows: WorkflowRenderer | None = None,
) -> Runtime:
    registry = registry or get_registry()
    ollama = ollama or OllamaClient()
    storage = storage or get_storage()
    comfyui = comfyui or ComfyUIClient()
    ocr = ocr or OcrClient()
    workflows = workflows or WorkflowRenderer()
    scheduler = GpuScheduler(session_factory, monitor=monitor or get_gpu_monitor())
    embedder = EmbeddingService(ollama, registry)
    llm = LLMService(ollama, registry, session_factory=session_factory)
    warmer = ModelWarmer(ollama, registry, scheduler, session_factory=session_factory)
    generation = GenerationService(comfyui, ollama, storage, scheduler, session_factory, registry, workflows, warmer=warmer)
    executor = ToolExecutor(session_factory, generation, llm, embedder, storage, scheduler, registry)
    agent = AgentService(llm, embedder, storage, scheduler, executor, session_factory, registry)
    return Runtime(
        session_factory=session_factory,
        registry=registry,
        ollama=ollama,
        embedder=embedder,
        storage=storage,
        comfyui=comfyui,
        ocr=ocr,
        scheduler=scheduler,
        llm=llm,
        generation=generation,
        executor=executor,
        agent=agent,
        workflows=workflows,
        rate_limiter=RateLimiter(settings.chat_rate_limit_per_minute),
        warmer=warmer,
    )


_runtime: Optional[Runtime] = None


def get_runtime() -> Runtime:
    global _runtime
    if _runtime is None:
        from app.db.connection import async_session_maker

        _runtime = build_runtime(async_session_maker)
    return _runtime


def set_runtime(runtime: Optional[Runtime]) -> None:
    global _runtime
    _runtime = runtime
