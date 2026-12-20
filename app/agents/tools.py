import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.registry import ModelRegistry, get_registry
from app.services.documents import build_rag_context, search_documents
from app.services.embeddings import EmbeddingService
from app.services.generation import GenerationError, GenerationService
from app.services.llm import LLMService
from app.services.memory import MemoryError, add_memory, search_memories
from app.services.storage import ObjectStorage

logger = logging.getLogger(__name__)


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": "Generate an image from a text prompt (or edit a stored image if image_key is given).",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "What to draw or how to edit the image."},
                    "model": {"type": "string", "description": "Optional image model id, e.g. sd15, epicrealism, sdxl-turbo."},
                    "width": {"type": "integer"},
                    "height": {"type": "integer"},
                    "steps": {"type": "integer"},
                    "image_key": {"type": "string", "description": "Optional key of a previously uploaded image to edit."},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_video",
            "description": "Generate a short video from a text prompt, or animate a stored image when image_key is given. Slow; needs user approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "model": {"type": "string", "description": "Optional video model id: wan22-ti2v-5b, wan21-t2v-1.3b, ltx-video-2b."},
                    "image_key": {"type": "string", "description": "Optional key of a stored image to animate."},
                    "length": {"type": "integer", "description": "Number of frames (auto-adjusted to 4n+1)."},
                    "width": {"type": "integer"},
                    "height": {"type": "integer"},
                    "fps": {"type": "integer"},
                    "steps": {"type": "integer"},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_documents",
            "description": "Search the user's uploaded documents (RAG) and return relevant passages with citations.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "top_k": {"type": "integer", "description": "Number of passages (1-10)."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_image",
            "description": "Answer a question about an image file stored in Xeno (by its file key).",
            "parameters": {
                "type": "object",
                "properties": {
                    "image_key": {"type": "string"},
                    "question": {"type": "string"},
                    "model": {"type": "string", "description": "Optional vision model id."},
                },
                "required": ["image_key", "question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": "Save a durable fact or preference about the user in long-term memory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "kind": {"type": "string", "enum": ["fact", "preference"]},
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_memory",
            "description": "Search long-term memory about the user.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_models",
            "description": "List available models, optionally filtered by capability (chat, vision, embeddings, image, video).",
            "parameters": {
                "type": "object",
                "properties": {"capability": {"type": "string"}},
            },
        },
    },
]

APPROVAL_TOOLS = {"generate_video"}


@dataclass
class ToolContext:
    user_id: UUID
    run_id: UUID
    outputs_used: int = 0
    max_outputs: int = 3
    artifacts: list[dict[str, Any]] = field(default_factory=list)


class ToolExecutor:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        generation: GenerationService,
        llm: LLMService,
        embedder: EmbeddingService,
        storage: ObjectStorage,
        scheduler: Any = None,
        registry: ModelRegistry | None = None,
    ):
        self.session_factory = session_factory
        self.generation = generation
        self.llm = llm
        self.embedder = embedder
        self.storage = storage
        self.scheduler = scheduler
        self.registry = registry or get_registry()

    @staticmethod
    def requires_approval(name: str) -> bool:
        return name in APPROVAL_TOOLS

    async def _load_owned_image(self, session: AsyncSession, user_id: UUID, key: str) -> tuple[bytes, str]:
        from app.db.models import Document

        key = key.strip()
        if not key:
            raise ValueError("image_key is empty")
        allowed = key.startswith(f"uploads/{user_id}/")
        if not allowed:
            from sqlalchemy import select

            doc = (
                await session.execute(
                    select(Document).where(Document.user_id == user_id, Document.s3_key == key)
                )
            ).scalars().first()
            allowed = doc is not None
        if not allowed:
            raise ValueError("Image key does not belong to this user")
        data = await self.storage.get_bytes(key)
        ext = key.rsplit(".", 1)[-1].lower() if "." in key else "png"
        ctype = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}" if ext in ("png", "webp") else "image/png"
        return data, ctype

    def _resolve_generation_model(self, capability: str, requested: Optional[str]) -> str:
        if requested:
            spec = self.registry.get(requested)
            if spec is None or spec.capability != capability:
                raise GenerationError(f"Unknown {capability} model: {requested}")
            return spec.id
        return self.registry.default(capability).id

    async def execute(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        handler: Callable[[dict[str, Any], ToolContext], Any] | None = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"Unknown tool: {name}"}
        started = time.monotonic()
        try:
            result = await handler(arguments or {}, ctx)
            result.setdefault("ok", True)
        except Exception as exc:  # noqa: BLE001 - errors are returned to the agent as observations
            logger.info("Tool %s failed: %s", name, exc)
            result = {"ok": False, "error": str(exc)[:1200]}
        result["_latency_ms"] = int((time.monotonic() - started) * 1000)
        return result

    async def _tool_generate_image(self, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        if ctx.outputs_used >= ctx.max_outputs:
            raise GenerationError(f"Generation limit reached ({ctx.max_outputs} outputs per run)")
        prompt = str(args.get("prompt", "")).strip()
        model_id = self._resolve_generation_model("image", args.get("model"))
        params: dict[str, Any] = {k: args[k] for k in ("width", "height", "steps", "seed") if k in args}
        image_bytes = None
        image_ctype = None
        image_key = args.get("image_key")
        async with self.session_factory() as session:
            if image_key:
                image_bytes, image_ctype = await self._load_owned_image(session, ctx.user_id, str(image_key))
                params["image_key"] = str(image_key)
            job = await self.generation.create_job(session, ctx.user_id, "image", model_id, prompt, params)
        job = await self.generation.run_job(job.id, image_bytes=image_bytes, image_content_type=image_ctype, acquire_lock=False)
        ctx.outputs_used += 1
        if job is None or job.status != "succeeded":
            raise GenerationError((job.error if job else "Job missing") or "Image generation failed")
        artifact = {"kind": "image", "job_id": str(job.id), "output_key": job.output_key, "model": model_id, "prompt": prompt}
        ctx.artifacts.append(artifact)
        return {"status": "succeeded", "job_id": str(job.id), "output_key": job.output_key, "model": model_id,
                "note": "The image is saved; it will be shown to the user automatically."}

    async def _tool_generate_video(self, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        if ctx.outputs_used >= ctx.max_outputs:
            raise GenerationError(f"Generation limit reached ({ctx.max_outputs} outputs per run)")
        prompt = str(args.get("prompt", "")).strip()
        model_id = self._resolve_generation_model("video", args.get("model"))
        params: dict[str, Any] = {k: args[k] for k in ("width", "height", "length", "fps", "steps", "seed") if k in args}
        image_bytes = None
        image_ctype = None
        image_key = args.get("image_key")
        async with self.session_factory() as session:
            if image_key:
                image_bytes, image_ctype = await self._load_owned_image(session, ctx.user_id, str(image_key))
                params["image_key"] = str(image_key)
            job = await self.generation.create_job(session, ctx.user_id, "video", model_id, prompt, params)
        job = await self.generation.run_job(job.id, image_bytes=image_bytes, image_content_type=image_ctype, acquire_lock=False)
        ctx.outputs_used += 1
        if job is None or job.status != "succeeded":
            raise GenerationError((job.error if job else "Job missing") or "Video generation failed")
        artifact = {"kind": "video", "job_id": str(job.id), "output_key": job.output_key, "model": model_id, "prompt": prompt}
        ctx.artifacts.append(artifact)
        return {"status": "succeeded", "job_id": str(job.id), "output_key": job.output_key, "model": model_id,
                "note": "The video is saved; it will be shown to the user automatically."}

    async def _tool_search_documents(self, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        if not query:
            raise ValueError("query is empty")
        top_k = max(1, min(10, int(args.get("top_k", 5) or 5)))
        async with self.session_factory() as session:
            chunks = await search_documents(session, self.embedder, ctx.user_id, query, top_k=top_k)
        if not chunks:
            return {"results": [], "note": "No relevant passages found in the user's documents."}
        return {
            "results": [c.to_dict() for c in chunks],
            "context": build_rag_context(chunks),
        }

    async def _tool_analyze_image(self, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        key = str(args.get("image_key", "")).strip()
        question = str(args.get("question", "Describe this image.")).strip()
        async with self.session_factory() as session:
            data, _ctype = await self._load_owned_image(session, ctx.user_id, key)
        reply = await self.llm.vision(question, data, model_id=args.get("model"), user_id=ctx.user_id, kind="agent_tool")
        return {"answer": reply.content, "model": reply.model_id}

    async def _tool_remember(self, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        content = str(args.get("content", "")).strip()
        kind = str(args.get("kind", "fact") or "fact")
        if kind not in ("fact", "preference"):
            kind = "fact"
        async with self.session_factory() as session:
            mem = await add_memory(session, self.embedder, ctx.user_id, content, kind=kind, source="agent")
        return {"saved": True, "id": str(mem.id), "kind": mem.kind, "content": mem.content}

    async def _tool_search_memory(self, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        if not query:
            raise MemoryError("query is empty")
        async with self.session_factory() as session:
            items = await search_memories(session, self.embedder, ctx.user_id, query)
        return {"results": [{"kind": i["kind"], "content": i["content"], "score": round(i["score"], 3)} for i in items]}

    async def _tool_list_models(self, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        capability = args.get("capability")
        specs = self.registry.list(capability)
        return {"models": [{"id": s.id, "name": s.name, "capability": s.capability, "description": s.description} for s in specs]}


def tool_result_for_llm(result: dict[str, Any], limit: int = 4000) -> str:
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > limit:
        return text[:limit] + "… (truncated)"
    return text
