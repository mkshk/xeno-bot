import json
import logging
from typing import Any, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, DbSession
from app.api.serializers import conversation_dict, message_dict
from app.core.config import settings
from app.core.runtime import Runtime, get_runtime
from app.db.models import Conversation, Document, Message
from app.services.documents import build_rag_context, search_documents
from app.services.gpu_scheduler import GpuBusyError
from app.services.memory import format_memory_context, search_memories
from app.models.registry import num_ctx
from app.services.chat_context import plan_chat

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])


async def _owned_conversation(session: AsyncSession, user_id: UUID, conversation_id: UUID) -> Conversation:
    conv = await session.get(Conversation, conversation_id)
    if conv is None or conv.user_id != user_id:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


async def _recent_messages(
    session: AsyncSession, conversation_id: UUID, limit: int = 1000, exclude_id: UUID | None = None
) -> list[Message]:
    """Conversation history, oldest first. The token budget (chat_context.window)
    decides how much of it reaches the model; the limit only bounds the query."""
    stmt = select(Message).where(Message.conversation_id == conversation_id)
    if exclude_id is not None:
        stmt = stmt.where(Message.id != exclude_id)
    rows = (await session.execute(stmt.order_by(Message.created_at.desc()).limit(limit))).scalars().all()
    return list(reversed(rows))


def http_gpu_busy(exc: GpuBusyError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_423_LOCKED,
        detail={
            "message": str(exc),
            "holder": exc.holder,
            "kind": exc.kind,
            "label": exc.label,
            "task_id": exc.task_id,
        },
    )


def http_embedding_unavailable(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=str(exc),
    )


class ConversationCreate(BaseModel):
    title: str = Field(default="New chat", max_length=200)
    model_id: Optional[str] = Field(default=None, max_length=80)


class ConversationUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    model_id: Optional[str] = Field(default=None, max_length=80)


class ChatRequest(BaseModel):
    conversation_id: Optional[UUID] = None
    message: str = Field(min_length=1)
    model_id: Optional[str] = None
    use_documents: bool = True
    document_ids: Optional[list[UUID]] = None
    image_key: Optional[str] = None
    # For hybrid reasoning models: show the model's thinking (slower). Ignored
    # by models that cannot think; reasoning-only models always think.
    think: Optional[bool] = None


@router.get("/conversations")
async def list_conversations(user: CurrentUser, session: DbSession) -> list[dict[str, Any]]:
    convs = (
        await session.execute(
            select(Conversation).where(Conversation.user_id == user.id).order_by(Conversation.updated_at.desc()).limit(200)
        )
    ).scalars().all()
    out = []
    for conv in convs:
        count = (
            await session.execute(select(func.count()).select_from(Message).where(Message.conversation_id == conv.id))
        ).scalar_one()
        last = (
            await session.execute(
                select(Message).where(Message.conversation_id == conv.id).order_by(Message.created_at.desc()).limit(1)
            )
        ).scalars().first()
        preview = (last.content[:120] if last and last.content else "")
        out.append(conversation_dict(conv, preview=preview, message_count=int(count)))
    return out


@router.post("/conversations", status_code=status.HTTP_201_CREATED)
async def create_conversation(body: ConversationCreate, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    conv = Conversation(user_id=user.id, title=body.title.strip() or "New chat", model_id=body.model_id)
    session.add(conv)
    await session.commit()
    await session.refresh(conv)
    return conversation_dict(conv)


@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: UUID, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    conv = await _owned_conversation(session, user.id, conversation_id)
    messages = (
        await session.execute(
            select(Message).where(Message.conversation_id == conv.id).order_by(Message.created_at.asc())
        )
    ).scalars().all()
    return {**conversation_dict(conv), "messages": [message_dict(m) for m in messages]}


@router.patch("/conversations/{conversation_id}")
async def update_conversation(conversation_id: UUID, body: ConversationUpdate, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    conv = await _owned_conversation(session, user.id, conversation_id)
    if body.title is not None:
        conv.title = body.title.strip()[:200] or conv.title
    if body.model_id is not None:
        conv.model_id = body.model_id
    await session.commit()
    await session.refresh(conv)
    return conversation_dict(conv)


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(conversation_id: UUID, user: CurrentUser, session: DbSession) -> None:
    conv = await _owned_conversation(session, user.id, conversation_id)
    await session.delete(conv)
    await session.commit()


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


async def _load_chat_image(session: AsyncSession, user_id: UUID, key: str) -> bytes:
    key = key.strip()
    allowed = key.startswith(f"uploads/{user_id}/")
    if not allowed:
        doc = (
            await session.execute(select(Document).where(Document.user_id == user_id, Document.s3_key == key))
        ).scalars().first()
        allowed = doc is not None
    if not allowed:
        raise HTTPException(status_code=403, detail="Image does not belong to this user")
    try:
        return await _load_storage_bytes(key)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Image not found")


async def _load_storage_bytes(key: str) -> bytes:
    return await _get_storage().get_bytes(key)


def _get_storage():
    from app.core.runtime import get_runtime as _get

    return _get().storage


class PrimeRequest(BaseModel):
    conversation_id: UUID
    model_id: Optional[str] = None


@router.post("/chat/prime", status_code=status.HTTP_202_ACCEPTED)
async def prime_conversation(
    body: PrimeRequest, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)
) -> dict[str, Any]:
    """Warm a conversation's prompt cache before the user sends (the UI calls this on open).

    Loads the model and replays the conversation's prefix with num_predict=1,
    exactly as the next message will start, so that message only processes the
    new turn. Fire-and-forget; skipped while another GPU task holds the lock.
    """
    await _owned_conversation(session, user.id, body.conversation_id)
    model_id = body.model_id
    if model_id is not None and runtime.registry.get(model_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown model id: {model_id}")
    warmer = runtime.warmer
    prime = await warmer.conversation_prime(body.conversation_id, model_id)
    spec = warmer.spec_for_tag(prime.tag) if prime else warmer.chat_spec(model_id)
    tasks = warmer.targets_for(spec.id) if spec else []
    if prime is not None:
        tasks.append(prime)
    started = warmer.warm(tasks, reason="conversation opened") if tasks else False
    return {
        "conversation_id": str(body.conversation_id),
        "model_id": spec.id if spec else None,
        "warming": started,
        "priming": started and prime is not None,
        "prefix_messages": len(prime.messages) if prime and prime.messages else 0,
    }


@router.post("/chat/stream")
async def chat_stream(body: ChatRequest, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)):
    if not runtime.rate_limiter.check(str(user.id)):
        raise HTTPException(status_code=429, detail="Too many messages; slow down for a minute.")
    message_text = body.message.strip()
    if not message_text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if len(message_text) > settings.max_input_chars:
        raise HTTPException(status_code=400, detail=f"Message too long (max {settings.max_input_chars} characters)")

    if body.conversation_id:
        conv = await _owned_conversation(session, user.id, body.conversation_id)
    else:
        conv = Conversation(user_id=user.id, title=message_text[:60], model_id=body.model_id)
        session.add(conv)
        await session.flush()

    user_msg = Message(
        conversation_id=conv.id,
        role="user",
        content=message_text,
        meta={"image_key": body.image_key} if body.image_key else {},
    )
    session.add(user_msg)
    await session.commit()
    await session.refresh(user_msg)
    await session.refresh(conv)

    model_spec = runtime.registry.get(body.model_id) if body.model_id else None
    is_vision = bool(body.image_key)
    if is_vision:
        model_label = model_spec.id if model_spec and model_spec.capability == "vision" else runtime.registry.default("vision").id
        kind = "vision"
        label = f"Vision ({model_label})"
    else:
        model_label = model_spec.id if model_spec and model_spec.capability == "chat" else runtime.registry.default("chat").id
        kind = "chat"
        label = f"Chat ({model_label})"

    try:
        lease = await runtime.scheduler.acquire(f"chat-{uuid4()}", kind, label, owner=f"user:{user.id}")
    except GpuBusyError as exc:
        raise http_gpu_busy(exc)

    conversation_id = conv.id
    user_message_id = user_msg.id
    history_rows = await _recent_messages(session, conv.id, exclude_id=user_msg.id)

    async def event_stream():
        citations: list[dict[str, Any]] = []
        meta_sent = False
        try:
            async with runtime.scheduler.hold(lease):
                async with runtime.session_factory() as gen_session:
                    try:
                        memory_items = await search_memories(gen_session, runtime.embedder, user.id, message_text)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Memory search failed: %s", exc)
                        memory_items = []
                    # No block at all without hits: "(none yet)" would only change the prompt.
                    memories_text = format_memory_context(memory_items, max_chars=2000) if memory_items else ""
                    rag_context = ""
                    if body.use_documents and not is_vision:
                        try:
                            chunks = await search_documents(
                                gen_session, runtime.embedder, user.id, message_text, document_ids=body.document_ids
                            )
                            citations = [c.to_dict() for c in chunks]
                            rag_context = build_rag_context(chunks)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Document search failed: %s", exc)
                    yield _sse({
                        "type": "meta",
                        "conversation_id": str(conversation_id),
                        "user_message_id": str(user_message_id),
                        "citations": citations,
                        "model": model_label,
                    })
                    meta_sent = True

                    final_text = ""
                    thinking_text = ""
                    prompt_tokens = 0
                    completion_tokens = 0
                    usage: dict[str, Any] = {}
                    used_model = model_label
                    if is_vision:
                        img = await _load_chat_image(gen_session, user.id, body.image_key or "")
                        reply = await runtime.llm.vision(
                            message_text,
                            img,
                            model_id=model_label,
                            user_id=user.id,
                            conversation_id=conversation_id,
                        )
                        used_model = reply.model_id
                        prompt_tokens, completion_tokens = reply.prompt_tokens, reply.completion_tokens
                        usage = dict(reply.usage)
                        final_text = reply.content
                        if final_text:
                            yield _sse({"type": "token", "content": final_text, "model": used_model})
                    else:
                        plan = plan_chat(
                            history_rows,
                            message_text,
                            num_ctx(runtime.registry.require(model_label)),
                            memories=memories_text,
                            rag_context=rag_context,
                        )
                        async for event in runtime.llm.stream_chat(
                            plan.messages,
                            model_id=model_label,
                            user_id=user.id,
                            conversation_id=conversation_id,
                            think=body.think,
                        ):
                            if event["type"] == "thinking":
                                thinking_text += event["content"]
                                yield _sse(event)
                            elif event["type"] == "token":
                                if event.get("content"):
                                    final_text += event["content"]
                                    yield _sse(event)
                            elif event["type"] == "done":
                                used_model = event.get("model", used_model)
                                prompt_tokens = event.get("prompt_tokens", 0)
                                completion_tokens = event.get("completion_tokens", 0)
                                usage = dict(event.get("usage") or {})
                                usage["history_messages"] = plan.history_used
                                usage["history_dropped"] = plan.history_dropped
                            elif event["type"] == "error":
                                yield _sse({"type": "error", "error": event.get("error", "Model error")})
                                return

                    assistant = Message(
                        conversation_id=conversation_id,
                        role="assistant",
                        content=final_text,
                        model_id=used_model,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        meta={
                            "citations": citations,
                            "memory_used": [m["content"] for m in memory_items],
                            **({"thinking": thinking_text[:20000]} if thinking_text else {}),
                            **({"usage": usage} if usage else {}),
                        },
                    )
                    gen_session.add(assistant)
                    conv_row = await gen_session.get(Conversation, conversation_id)
                    if conv_row is not None:
                        conv_row.updated_at = func.now()
                        if not conv_row.title or conv_row.title == "New chat":
                            conv_row.title = message_text[:60]
                    await gen_session.commit()
                    await gen_session.refresh(assistant)
                    yield _sse({
                        "type": "done",
                        "conversation_id": str(conversation_id),
                        "message_id": str(assistant.id),
                        "model": used_model,
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "usage": usage,
                        "citations": citations,
                    })
        except Exception as exc:  # noqa: BLE001 - surface as SSE error
            logger.exception("Chat stream failed")
            if not meta_sent:
                yield _sse({"type": "meta", "conversation_id": str(conversation_id), "model": model_label, "citations": []})
            yield _sse({"type": "error", "error": str(exc)})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
