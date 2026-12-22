import base64
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import ExecutionLog
from app.models.registry import ModelRegistry, ModelSpec, get_registry, num_ctx, think_flag
from app.services.ollama_client import ChatResult, OllamaClient, OllamaError

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


async def record_execution(
    session_factory: Optional[async_sessionmaker[AsyncSession]],
    **fields: Any,
) -> None:
    if session_factory is None:
        return
    try:
        async with session_factory() as session:
            session.add(ExecutionLog(**fields))
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - tracing must never break the request
        logger.warning("Failed to record execution log: %s", exc)


@dataclass
class LLMReply:
    content: str
    tool_calls: list[dict[str, Any]]
    model_id: str
    prompt_tokens: int
    completion_tokens: int
    raw: dict[str, Any]
    usage: dict[str, Any] = field(default_factory=dict)


class LLMService:
    def __init__(
        self,
        ollama: OllamaClient,
        registry: ModelRegistry | None = None,
        session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    ):
        self.ollama = ollama
        self.registry = registry or get_registry()
        self.session_factory = session_factory

    async def chat(
        self,
        capability: str,
        messages: list[dict[str, Any]],
        model_id: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        format: dict[str, Any] | str | None = None,
        options: dict[str, Any] | None = None,
        user_id: Optional[UUID] = None,
        conversation_id: Optional[UUID] = None,
        kind: Optional[str] = None,
        max_tokens: int | None = None,
        log_prompt: str | None = None,
        think: bool | None = None,
    ) -> LLMReply:
        """Non-streaming call (agent steps, vision, structured output).

        Hybrid models do not think here unless `think=True` is passed: it would
        add latency to every agent step and can corrupt JSON-format replies."""
        chain = self.registry.resolve_chain(capability, model_id)
        errors: list[str] = []
        opts = dict(options or {})
        if max_tokens:
            opts.setdefault("num_predict", max_tokens)
        for spec in chain:
            model_name = spec.model or spec.id
            started = time.monotonic()
            prompt_text = log_prompt or json.dumps(messages[-1], ensure_ascii=False)[:4000]
            spec_opts = {**opts, "num_ctx": num_ctx(spec)}  # constant per tag: never forces a reload
            try:
                result: ChatResult = await self.ollama.chat(
                    model_name, messages, tools=tools, format=format, options=spec_opts, think=think_flag(spec, think)
                )
            except OllamaError as exc:
                errors.append(f"{spec.id}: {exc}")
                await record_execution(
                    self.session_factory,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    kind=kind or capability,
                    model_id=spec.id,
                    prompt=prompt_text,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    status="error",
                    error=str(exc)[:2000],
                )
                continue
            await record_execution(
                self.session_factory,
                user_id=user_id,
                conversation_id=conversation_id,
                kind=kind or capability,
                model_id=spec.id,
                prompt=prompt_text,
                response=result.content[:8000],
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                cached_tokens=result.usage.get("cache_read_tokens", 0),
                latency_ms=int((time.monotonic() - started) * 1000),
                status="ok",
                meta={
                    "tool_calls": [tc.get("function", {}).get("name") for tc in result.tool_calls],
                    "usage": {**result.usage, "context_window": spec_opts["num_ctx"]},
                },
            )
            return LLMReply(
                content=result.content,
                tool_calls=result.tool_calls,
                model_id=spec.id,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                raw=result.raw,
                usage={**result.usage, "context_window": spec_opts["num_ctx"]},
            )
        raise LLMError("All chat models failed: " + "; ".join(errors))

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        model_id: str | None = None,
        options: dict[str, Any] | None = None,
        user_id: Optional[UUID] = None,
        conversation_id: Optional[UUID] = None,
        kind: str = "chat",
        max_tokens: int | None = None,
        think: bool | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yields {"type": "thinking"|"token", "content"} chunks, then "done"."""
        chain = self.registry.resolve_chain("chat", model_id)
        errors: list[str] = []
        opts = dict(options or {})
        if max_tokens:
            opts.setdefault("num_predict", max_tokens)
        for spec in chain:
            model_name = spec.model or spec.id
            started = time.monotonic()
            started_emitting = False
            full: list[str] = []
            prompt_tokens = 0
            completion_tokens = 0
            usage: dict[str, Any] = {}
            first_token_at: float | None = None
            spec_opts = {**opts, "num_ctx": num_ctx(spec)}  # constant per tag: never forces a reload
            try:
                async for chunk in self.ollama.chat_stream(
                    model_name, messages, options=spec_opts, think=think_flag(spec, think)
                ):
                    if chunk.get("thinking"):
                        started_emitting = True
                        first_token_at = first_token_at or time.monotonic()
                        yield {"type": "thinking", "content": chunk["thinking"], "model": spec.id}
                    content = chunk.get("content", "")
                    if content:
                        started_emitting = True
                        first_token_at = first_token_at or time.monotonic()
                        full.append(content)
                    if chunk.get("done"):
                        prompt_tokens = chunk.get("prompt_tokens", 0) or prompt_tokens
                        completion_tokens = chunk.get("completion_tokens", 0) or completion_tokens
                        usage = dict(chunk.get("usage") or {})
                    yield {"type": "token", "content": content, "model": spec.id}
            except OllamaError as exc:
                errors.append(f"{spec.id}: {exc}")
                await record_execution(
                    self.session_factory,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    kind=kind,
                    model_id=spec.id,
                    prompt=json.dumps(messages[-1], ensure_ascii=False)[:4000],
                    latency_ms=int((time.monotonic() - started) * 1000),
                    status="error",
                    error=str(exc)[:2000],
                )
                if started_emitting:
                    yield {"type": "error", "error": str(exc)}
                    return
                continue
            await record_execution(
                self.session_factory,
                user_id=user_id,
                conversation_id=conversation_id,
                kind=kind,
                model_id=spec.id,
                prompt=json.dumps(messages[-1], ensure_ascii=False)[:4000],
                response="".join(full)[:8000],
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cached_tokens=usage.get("cache_read_tokens", 0),
                latency_ms=int((time.monotonic() - started) * 1000),
                status="ok",
                meta={"usage": usage},
            )
            usage["context_window"] = spec_opts["num_ctx"]
            if first_token_at is not None:
                usage["ttft_ms"] = round((first_token_at - started) * 1000)
            yield {
                "type": "done",
                "model": spec.id,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "usage": usage,
                "content": "".join(full),
            }
            return
        raise LLMError("All chat models failed: " + "; ".join(errors))

    async def vision(
        self,
        prompt: str,
        image_bytes: bytes,
        model_id: str | None = None,
        user_id: Optional[UUID] = None,
        conversation_id: Optional[UUID] = None,
        max_tokens: int | None = None,
        kind: str = "vision",
    ) -> LLMReply:
        from app.services.prompts import get_prompt

        image_b64 = base64.b64encode(image_bytes).decode("ascii")
        messages = [
            {"role": "system", "content": get_prompt("vision_system")},
            {"role": "user", "content": prompt, "images": [image_b64]},
        ]
        return await self.chat(
            "vision",
            messages,
            model_id=model_id,
            user_id=user_id,
            conversation_id=conversation_id,
            max_tokens=max_tokens,
            kind=kind,
            log_prompt=f"[image {len(image_bytes)} bytes] {prompt}"[:4000],
        )

    async def chat_json(
        self,
        capability: str,
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
        model_id: str | None = None,
        user_id: Optional[UUID] = None,
        kind: str = "structured",
    ) -> dict[str, Any]:
        reply = await self.chat(capability, messages, model_id=model_id, format=schema, user_id=user_id, kind=kind)
        try:
            return json.loads(reply.content)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Model {reply.model_id} returned invalid JSON: {reply.content[:200]}") from exc
