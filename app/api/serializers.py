from typing import Any

from app.db.models import AgentRun, Conversation, Document, GenerationJob, Memory, Message


def user_dict(user) -> dict[str, Any]:
    return {
        "id": str(user.id),
        "email": user.email,
        "display_name": user.display_name or "",
        "created_at": user.created_at.isoformat() if user.created_at else "",
    }


def message_dict(message: Message) -> dict[str, Any]:
    return {
        "id": str(message.id),
        "conversation_id": str(message.conversation_id),
        "role": message.role,
        "content": message.content,
        "model_id": message.model_id,
        "meta": message.meta or {},
        "prompt_tokens": message.prompt_tokens,
        "completion_tokens": message.completion_tokens,
        "created_at": message.created_at.isoformat() if message.created_at else "",
    }


def conversation_dict(conv: Conversation, preview: str | None = None, message_count: int | None = None) -> dict[str, Any]:
    data = {
        "id": str(conv.id),
        "title": conv.title,
        "model_id": conv.model_id,
        "created_at": conv.created_at.isoformat() if conv.created_at else "",
        "updated_at": conv.updated_at.isoformat() if conv.updated_at else "",
    }
    if preview is not None:
        data["preview"] = preview
    if message_count is not None:
        data["message_count"] = message_count
    return data


def job_dict(job: GenerationJob) -> dict[str, Any]:
    return {
        "id": str(job.id),
        "kind": job.kind,
        "model_id": job.model_id,
        "prompt": job.prompt,
        "params": job.params or {},
        "status": job.status,
        "output_key": job.output_key,
        "output_url": f"/api/files/{job.output_key}" if job.output_key else None,
        "error": job.error,
        "stage": job.stage,
        "progress": job.progress,
        "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
        "duration_ms": job.duration_ms,
        "gpu_seconds": job.gpu_seconds,
        "created_at": job.created_at.isoformat() if job.created_at else "",
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


def document_dict(doc: Document) -> dict[str, Any]:
    return {
        "id": str(doc.id),
        "title": doc.title,
        "filename": doc.filename,
        "s3_key": doc.s3_key,
        "content_type": doc.content_type,
        "size_bytes": doc.size_bytes,
        "status": doc.status,
        "error": doc.error,
        "page_count": doc.page_count,
        "chunk_count": doc.chunk_count,
        "created_at": doc.created_at.isoformat() if doc.created_at else "",
        "updated_at": doc.updated_at.isoformat() if doc.updated_at else "",
    }


def memory_dict(mem: Memory) -> dict[str, Any]:
    return {
        "id": str(mem.id),
        "kind": mem.kind,
        "content": mem.content,
        "source": mem.source,
        "importance": mem.importance,
        "created_at": mem.created_at.isoformat() if mem.created_at else "",
        "updated_at": mem.updated_at.isoformat() if mem.updated_at else "",
    }


def run_dict(run: AgentRun) -> dict[str, Any]:
    state = run.state or {}
    return {
        "id": str(run.id),
        "conversation_id": str(run.conversation_id) if run.conversation_id else None,
        "model_id": run.model_id,
        "input": run.input,
        "status": run.status,
        "output": run.output,
        "steps": run.steps or [],
        "pending_approval": run.pending_approval,
        "artifacts": state.get("artifacts", []),
        "total_tokens": run.total_tokens,
        "latency_ms": run.latency_ms,
        "created_at": run.created_at.isoformat() if run.created_at else "",
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }
