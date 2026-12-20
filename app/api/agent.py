from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.chat import http_gpu_busy
from app.api.deps import CurrentUser, DbSession
from app.api.serializers import run_dict
from app.core.runtime import Runtime, get_runtime
from app.db.models import AgentRun, Conversation, Message
from app.services.agent_service import AgentError
from app.services.gpu_scheduler import GpuBusyError

router = APIRouter(prefix="/api/agent", tags=["agent"])


class AgentRequest(BaseModel):
    conversation_id: Optional[UUID] = None
    message: str = Field(min_length=1)
    model_id: Optional[str] = None
    image_key: Optional[str] = None


class ApproveRequest(BaseModel):
    approve: bool


async def _save_assistant_message(
    session: AsyncSession, conversation_id: UUID | None, run: AgentRun
) -> None:
    if conversation_id is None or run.status != "completed":
        return
    artifacts = (run.state or {}).get("artifacts", [])
    text = run.output or ""
    if artifacts:
        notes = []
        for art in artifacts:
            notes.append(f"[{art.get('kind', 'output')}]({art.get('output_key')})")
        if not text:
            text = "Generated: " + ", ".join(notes)
    msg = Message(
        conversation_id=conversation_id,
        role="assistant",
        content=text,
        model_id=(run.state or {}).get("model_used") or run.model_id,
        prompt_tokens=run.total_tokens if run.total_tokens else None,
        meta={"run_id": str(run.id), "artifacts": artifacts, "steps": len(run.steps or [])},
    )
    session.add(msg)
    conv = await session.get(Conversation, conversation_id)
    if conv is not None:
        conv.updated_at = func_now()
    await session.commit()


def func_now():
    from sqlalchemy import func

    return func.now()


@router.post("/run")
async def agent_run(body: AgentRequest, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    if not runtime.rate_limiter.check(str(user.id)):
        raise HTTPException(status_code=429, detail="Too many messages; slow down for a minute.")
    text = body.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if body.conversation_id:
        conv = await session.get(Conversation, body.conversation_id)
        if conv is None or conv.user_id != user.id:
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        conv = Conversation(user_id=user.id, title=text[:60], model_id=body.model_id)
        session.add(conv)
        await session.flush()
    session.add(Message(conversation_id=conv.id, role="user", content=text, meta={"image_key": body.image_key} if body.image_key else {}))
    await session.commit()
    conversation_id = conv.id
    try:
        run = await runtime.agent.run(
            user.id,
            text,
            conversation_id=conversation_id,
            model_id=body.model_id,
            image_key=body.image_key,
        )
    except GpuBusyError as exc:
        raise http_gpu_busy(exc)
    except AgentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await _save_assistant_message(session, conversation_id, run)
    return run_dict(run)


@router.post("/runs/{run_id}/approve")
async def agent_approve(run_id: UUID, body: ApproveRequest, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    try:
        run = await runtime.agent.resume(user.id, run_id, body.approve)
    except GpuBusyError as exc:
        raise http_gpu_busy(exc)
    except AgentError as exc:
        message = str(exc)
        code = 404 if "not found" in message.lower() else 400
        raise HTTPException(status_code=code, detail=message)
    await _save_assistant_message(session, run.conversation_id, run)
    return run_dict(run)


@router.get("/runs")
async def list_runs(user: CurrentUser, session: DbSession, conversation_id: Optional[UUID] = None, limit: int = 20) -> list[dict[str, Any]]:
    stmt = select(AgentRun).where(AgentRun.user_id == user.id)
    if conversation_id:
        stmt = stmt.where(AgentRun.conversation_id == conversation_id)
    runs = (
        await session.execute(stmt.order_by(AgentRun.created_at.desc()).limit(max(1, min(100, limit))))
    ).scalars().all()
    return [run_dict(r) for r in runs]


@router.get("/runs/{run_id}")
async def get_run(run_id: UUID, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    run = await session.get(AgentRun, run_id)
    if run is None or run.user_id != user.id:
        raise HTTPException(status_code=404, detail="Agent run not found")
    return run_dict(run)
