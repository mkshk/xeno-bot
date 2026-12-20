import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.graph import AgentState, build_agent_graph, run_agent_graph
from app.agents.tools import ToolContext, ToolExecutor, tool_result_for_llm
from app.core.config import settings
from app.db.models import AgentRun, Conversation, Message
from app.models.registry import ModelRegistry, get_registry
from app.services.embeddings import EmbeddingService
from app.services.gpu_scheduler import GpuScheduler
from app.services.llm import LLMService
from app.services.memory import format_memory_context, search_memories
from app.services.prompts import render_prompt
from app.services.storage import ObjectStorage

logger = logging.getLogger(__name__)


class AgentError(RuntimeError):
    pass


class AgentService:
    def __init__(
        self,
        llm: LLMService,
        embedder: EmbeddingService,
        storage: ObjectStorage,
        scheduler: GpuScheduler,
        executor: ToolExecutor,
        session_factory: async_sessionmaker[AsyncSession],
        registry: ModelRegistry | None = None,
    ):
        self.llm = llm
        self.embedder = embedder
        self.storage = storage
        self.scheduler = scheduler
        self.executor = executor
        self.session_factory = session_factory
        self.registry = registry or get_registry()

    def _pick_model(self, model_id: str | None) -> str:
        if model_id:
            spec = self.registry.get(model_id)
            if spec is None:
                raise AgentError(f"Unknown chat model: {model_id}")
            if spec.capability != "chat":
                raise AgentError(f"{model_id} is not a chat model")
            if spec.tools:
                return spec.id
        for spec in self.registry.resolve_chain("chat", model_id):
            if spec.capability == "chat" and spec.tools:
                return spec.id
        return self.registry.default("chat").id

    async def _history(self, session: AsyncSession, user_id: UUID, conversation_id: UUID | None) -> list[dict[str, str]]:
        if conversation_id is None:
            return []
        conv = await session.get(Conversation, conversation_id)
        if conv is None or conv.user_id != user_id:
            return []
        rows = (
            await session.execute(
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at.desc())
                .limit(10)
            )
        ).scalars().all()
        history: list[dict[str, str]] = []
        for msg in reversed(rows):
            if msg.role in ("user", "assistant") and msg.content:
                history.append({"role": msg.role, "content": msg.content[:3000]})
        return history

    async def _memory_context(self, session: AsyncSession, user_id: UUID, query: str) -> str:
        try:
            items = await search_memories(session, self.embedder, user_id, query)
        except Exception as exc:  # noqa: BLE001 - memory lookup should not block chat
            logger.warning("Memory search failed: %s", exc)
            items = []
        return format_memory_context(items, max_chars=2000)

    async def _finish_graph(
        self,
        run: AgentRun,
        compiled: Any,
        state: AgentState,
        ctx: ToolContext,
        started: float,
    ) -> AgentRun:
        result = await run_agent_graph(compiled, state, settings.agent_max_steps)
        run.steps = result.get("steps", [])
        run.output = result.get("final")
        run.total_tokens = int(result.get("total_tokens", 0) or 0)
        run.pending_approval = result.get("pending_approval")
        if run.pending_approval:
            run.status = "awaiting_approval"
            run.finished_at = None
        elif result.get("final") is not None:
            run.status = "completed"
            run.finished_at = datetime.now(timezone.utc)
        else:
            run.status = "completed"
            run.finished_at = datetime.now(timezone.utc)
        run.latency_ms = int((time.monotonic() - started) * 1000)
        run.state = {
            "messages": result.get("messages", state.get("messages", [])),
            "model_id": state.get("model_id"),
            "model_used": result.get("model_used", state.get("model_used", "")),
            "total_tokens": run.total_tokens,
            "outputs": ctx.outputs_used,
            "artifacts": list(ctx.artifacts),
        }
        return run

    async def run(
        self,
        user_id: UUID,
        message: str,
        conversation_id: UUID | None = None,
        model_id: str | None = None,
        image_key: str | None = None,
    ) -> AgentRun:
        message = message.strip()
        if not message:
            raise AgentError("Message cannot be empty")
        if len(message) > settings.max_input_chars:
            raise AgentError(f"Message is too long (max {settings.max_input_chars} chars)")
        chosen_model = self._pick_model(model_id)
        run_id = uuid4()
        lease_label = f"agent run ({chosen_model})"
        async with self.scheduler.lease(str(run_id), "agent", lease_label, owner="agent"):
            started = time.monotonic()
            async with self.session_factory() as session:
                memories = await self._memory_context(session, user_id, message)
                history = await self._history(session, user_id, conversation_id)
                system = render_prompt(
                    "agent_system",
                    today=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    memories=memories,
                )
                run = AgentRun(
                    id=run_id,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    model_id=chosen_model,
                    input=message,
                    status="running",
                    steps=[],
                    state={},
                )
                session.add(run)
                await session.commit()

                user_content = message
                if image_key:
                    user_content = f"{message}\n\n[Attached image_key: {image_key}. Use analyze_image or generate_image/generate_video with this key.]"
                messages: list[dict[str, Any]] = [{"role": "system", "content": system}, *history, {"role": "user", "content": user_content}]
                ctx = ToolContext(user_id=user_id, run_id=run_id, max_outputs=settings.agent_max_outputs_per_run)
                compiled = build_agent_graph(
                    self.llm, self.executor, ctx,
                    max_steps=settings.agent_max_steps,
                    max_tokens=settings.agent_max_tokens,
                    user_id=user_id,
                    conversation_id=conversation_id,
                )
                state: AgentState = {
                    "messages": messages,
                    "steps": [],
                    "model_id": chosen_model,
                    "model_used": "",
                    "total_tokens": 0,
                    "outputs": 0,
                    "artifacts": [],
                    "iteration": 0,
                    "tool_calls_queue": [],
                    "pending_approval": None,
                    "final": None,
                }
                try:
                    run = await self._finish_graph(run, compiled, state, ctx, started)
                except Exception as exc:  # noqa: BLE001 - persist failure on the run
                    logger.exception("Agent run %s failed", run_id)
                    run.status = "failed"
                    run.output = None
                    run.pending_approval = None
                    run.state = {**run.state, "error": str(exc)[:2000]}
                    run.latency_ms = int((time.monotonic() - started) * 1000)
                    run.finished_at = datetime.now(timezone.utc)
                    await session.commit()
                    raise AgentError(str(exc)) from exc
                await session.commit()
                await session.refresh(run)
                return run

    async def resume(self, user_id: UUID, run_id: UUID, approve: bool) -> AgentRun:
        async with self.scheduler.lease(f"{run_id}-approval", "agent", "agent approval", owner="agent"):
            started = time.monotonic()
            async with self.session_factory() as session:
                run = await session.get(AgentRun, run_id)
                if run is None or run.user_id != user_id:
                    raise AgentError("Agent run not found")
                if run.status != "awaiting_approval" or not run.pending_approval:
                    raise AgentError("This run is not waiting for approval")
                pending = dict(run.pending_approval)
                state_data = dict(run.state or {})
                messages = list(state_data.get("messages", []))
                steps = list(run.steps or [])
                ctx = ToolContext(
                    user_id=user_id,
                    run_id=run_id,
                    outputs_used=int(state_data.get("outputs", 0) or 0),
                    max_outputs=settings.agent_max_outputs_per_run,
                    artifacts=list(state_data.get("artifacts", [])),
                )
                tool_name = pending.get("tool")
                arguments = pending.get("arguments") or {}
                if approve:
                    tool_started = time.monotonic()
                    result = await self.executor.execute(tool_name, arguments, ctx)
                    steps.append({
                        "type": "tool",
                        "name": tool_name,
                        "arguments": arguments,
                        "approved": True,
                        "ok": bool(result.get("ok", True)),
                        "result": {k: v for k, v in result.items() if k != "_latency_ms"},
                        "latency_ms": int((time.monotonic() - tool_started) * 1000),
                    })
                else:
                    result = {"ok": False, "error": "User denied this action. Do not retry it unless the user asks again."}
                    steps.append({"type": "approval", "tool": tool_name, "approved": False})
                messages.append({"role": "tool", "tool_name": tool_name, "content": tool_result_for_llm(result)})
                compiled = build_agent_graph(
                    self.llm, self.executor, ctx,
                    max_steps=settings.agent_max_steps,
                    max_tokens=settings.agent_max_tokens,
                    user_id=user_id,
                    conversation_id=run.conversation_id,
                )
                model_id = state_data.get("model_id") or run.model_id
                state: AgentState = {
                    "messages": messages,
                    "steps": steps,
                    "model_id": model_id,
                    "model_used": state_data.get("model_used", run.model_id),
                    "total_tokens": int(state_data.get("total_tokens", run.total_tokens) or 0),
                    "outputs": ctx.outputs_used,
                    "artifacts": list(ctx.artifacts),
                    "iteration": max(1, len([s for s in steps if s.get("type") == "llm"])),
                    "tool_calls_queue": [],
                    "pending_approval": None,
                    "final": None,
                }
                run.pending_approval = None
                try:
                    run = await self._finish_graph(run, compiled, state, ctx, started)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Agent resume %s failed", run_id)
                    run.status = "failed"
                    run.state = {**state_data, "error": str(exc)[:2000]}
                    run.finished_at = datetime.now(timezone.utc)
                    await session.commit()
                    raise AgentError(str(exc)) from exc
                await session.commit()
                await session.refresh(run)
                return run
