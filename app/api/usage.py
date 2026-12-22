"""Token accounting: per-model totals with prompt-cache hit rates."""
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from app.api.deps import CurrentUser, DbSession
from app.core.config import settings
from app.core.runtime import Runtime, get_runtime
from app.db.models import ExecutionLog
from app.models.registry import num_ctx

router = APIRouter(prefix="/api/usage", tags=["usage"])


def _rate(cached: int, prompt: int) -> float | None:
    return round(cached / prompt, 3) if prompt else None


@router.get("")
async def usage(
    user: CurrentUser,
    session: DbSession,
    runtime: Runtime = Depends(get_runtime),
    days: int = Query(default=30, ge=1, le=3650),
) -> dict[str, Any]:
    """Tokens per model over the last `days`, like a hosted API's usage page.

    prompt_tokens = input_tokens (processed fresh) + cache_read_tokens (reused
    from the KV/prompt cache); output_tokens were generated.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        await session.execute(
            select(
                ExecutionLog.model_id,
                func.count(),
                func.coalesce(func.sum(ExecutionLog.prompt_tokens), 0),
                func.coalesce(func.sum(ExecutionLog.cached_tokens), 0),
                func.coalesce(func.sum(ExecutionLog.completion_tokens), 0),
                func.avg(ExecutionLog.latency_ms),
            )
            .where(
                ExecutionLog.user_id == user.id,
                ExecutionLog.status == "ok",
                ExecutionLog.created_at >= since,
            )
            .group_by(ExecutionLog.model_id)
            .order_by(func.count().desc())
        )
    ).all()
    models: list[dict[str, Any]] = []
    totals = {"requests": 0, "prompt_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
    for model_id, count, prompt, cached, output, latency in rows:
        prompt, cached, output = int(prompt), int(cached), int(output)
        spec = runtime.registry.get(model_id)
        models.append({
            "model_id": model_id,
            "requests": int(count),
            "prompt_tokens": prompt,
            "input_tokens": prompt - cached,
            "cache_read_tokens": cached,
            "output_tokens": output,
            "cache_hit_rate": _rate(cached, prompt),
            "avg_latency_ms": round(float(latency)) if latency is not None else None,
            "context_window": num_ctx(spec) if spec and spec.backend == "ollama" else None,
        })
        totals["requests"] += int(count)
        totals["prompt_tokens"] += prompt
        totals["cache_read_tokens"] += cached
        totals["output_tokens"] += output
    totals["input_tokens"] = totals["prompt_tokens"] - totals["cache_read_tokens"]
    totals["cache_hit_rate"] = _rate(totals["cache_read_tokens"], totals["prompt_tokens"])
    return {
        "days": days,
        "totals": totals,
        "models": models,
        "cache": {
            "prime_ttl_s": settings.prompt_cache_ttl_s,
            "prime_max_conversations": settings.prompt_cache_prime_max,
            "keep_alive": settings.ollama_keep_alive,
            "primes_since_start": runtime.warmer.primed,
        },
    }
