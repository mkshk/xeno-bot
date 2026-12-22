import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.db.models import GPULock
from app.services.gpu_monitor import GpuMonitor, get_gpu_monitor

logger = logging.getLogger(__name__)


class GpuBusyError(RuntimeError):
    def __init__(self, holder: Optional[str], kind: Optional[str], label: Optional[str], task_id: Optional[str]):
        self.holder = holder
        self.kind = kind
        self.label = label
        self.task_id = task_id
        busy_for = label or kind or "a GPU task"
        super().__init__(f"GPU is busy with {busy_for}. Wait for it to finish before starting another task.")


@dataclass
class GpuLease:
    task_id: str
    kind: str
    label: str
    owner: str
    acquired_at: datetime
    released: bool = False


class GpuScheduler:
    """Single-task GPU lock persisted in Postgres (works across API workers).

    A single row holds the current lease. Acquisition is an atomic conditional
    UPDATE, so two concurrent requests can never both win; stale leases expire
    via expires_ts unless the heartbeat keeps them alive.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        ttl_s: int | None = None,
        heartbeat_s: int | None = None,
        monitor: GpuMonitor | None = None,
        clock=time.time,
    ):
        self.session_factory = session_factory
        self.ttl_s = ttl_s or settings.gpu_lock_ttl_s
        self.heartbeat_s = heartbeat_s or max(1, min(settings.gpu_heartbeat_s, self.ttl_s // 3))
        self.monitor = monitor or get_gpu_monitor()
        self.clock = clock
        self._row_ready = False

    async def _ensure_row(self, session: AsyncSession) -> None:
        if self._row_ready:
            return
        row = await session.get(GPULock, 1)
        if row is None:
            session.add(GPULock(id=1))
            try:
                await session.commit()
            except Exception:  # noqa: BLE001 - concurrent insert of the singleton row
                await session.rollback()
        self._row_ready = True

    async def acquire(self, task_id: str, kind: str, label: str, owner: str = "api") -> GpuLease:
        now_ts = self.clock()
        now = datetime.now(timezone.utc)
        expires = now_ts + self.ttl_s
        async with self.session_factory() as session:
            await self._ensure_row(session)
            result = await session.execute(
                update(GPULock)
                .where(GPULock.id == 1)
                .where((GPULock.holder.is_(None)) | (GPULock.expires_ts.is_(None)) | (GPULock.expires_ts < now_ts))
                .values(
                    holder=owner,
                    task_id=task_id,
                    kind=kind,
                    label=label,
                    acquired_at=now,
                    heartbeat_at=now,
                    expires_at=datetime.fromtimestamp(expires, tz=timezone.utc),
                    expires_ts=expires,
                    released_at=None,
                )
            )
            await session.commit()
            if result.rowcount == 1:
                return GpuLease(task_id=task_id, kind=kind, label=label, owner=owner, acquired_at=now)
            current = await session.get(GPULock, 1)
            raise GpuBusyError(
                current.holder if current else None,
                current.kind if current else None,
                current.label if current else None,
                current.task_id if current else None,
            )

    async def wait_acquire(
        self,
        task_id: str,
        kind: str,
        label: str,
        owner: str = "api",
        timeout_s: float | None = None,
        poll_interval_s: float = 2.0,
    ) -> GpuLease:
        deadline = time.monotonic() + (timeout_s if timeout_s is not None else settings.ingest_lock_wait_s)
        while True:
            try:
                return await self.acquire(task_id, kind, label, owner)
            except GpuBusyError:
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(poll_interval_s)

    async def heartbeat(self, task_id: str) -> bool:
        now_ts = self.clock()
        async with self.session_factory() as session:
            result = await session.execute(
                update(GPULock)
                .where(GPULock.id == 1, GPULock.task_id == task_id)
                .values(heartbeat_at=datetime.now(timezone.utc), expires_ts=now_ts + self.ttl_s,
                        expires_at=datetime.fromtimestamp(now_ts + self.ttl_s, tz=timezone.utc))
            )
            await session.commit()
            return result.rowcount == 1

    async def release(self, task_id: str, gpu_seconds: float | None = None) -> bool:
        async with self.session_factory() as session:
            lock = await session.get(GPULock, 1)
            if lock is None or lock.task_id != task_id:
                return False
            elapsed = gpu_seconds
            if elapsed is None and lock.acquired_at is not None:
                acquired = lock.acquired_at
                if acquired.tzinfo is None:
                    acquired = acquired.replace(tzinfo=timezone.utc)
                elapsed = max(0.0, (datetime.now(timezone.utc) - acquired).total_seconds())
            lock.holder = None
            lock.task_id = None
            lock.kind = None
            lock.label = None
            lock.expires_at = None
            lock.expires_ts = None
            lock.released_at = datetime.now(timezone.utc)
            lock.tasks_completed = (lock.tasks_completed or 0) + 1
            lock.total_gpu_seconds = (lock.total_gpu_seconds or 0.0) + float(elapsed or 0.0)
            await session.commit()
            return True

    async def reset(self) -> bool:
        """Clear the lock unconditionally. Only for API startup: the API is the
        single process that takes this lock, so any holder at boot belongs to a
        process that no longer exists."""
        async with self.session_factory() as session:
            result = await session.execute(
                update(GPULock)
                .where(GPULock.id == 1, GPULock.holder.is_not(None))
                .values(holder=None, task_id=None, kind=None, label=None, expires_at=None, expires_ts=None,
                        released_at=datetime.now(timezone.utc))
            )
            await session.commit()
            return result.rowcount == 1

    async def reap_expired(self) -> bool:
        now_ts = self.clock()
        async with self.session_factory() as session:
            result = await session.execute(
                update(GPULock)
                .where(GPULock.id == 1, GPULock.holder.is_not(None), GPULock.expires_ts < now_ts)
                .values(holder=None, task_id=None, kind=None, label=None, expires_at=None, expires_ts=None,
                        released_at=datetime.now(timezone.utc))
            )
            await session.commit()
            return result.rowcount == 1

    async def status(self) -> dict[str, Any]:
        async with self.session_factory() as session:
            lock = await session.get(GPULock, 1)
        now_ts = self.clock()
        locked = bool(lock and lock.holder and (lock.expires_ts is None or lock.expires_ts >= now_ts))
        return {
            "locked": locked,
            "holder": lock.holder if locked else None,
            "task_id": lock.task_id if locked else None,
            "kind": lock.kind if locked else None,
            "label": lock.label if locked else None,
            "acquired_at": lock.acquired_at.isoformat() if locked and lock.acquired_at else None,
            "expires_at": lock.expires_at.isoformat() if locked and lock.expires_at else None,
            "tasks_completed": lock.tasks_completed if lock else 0,
            "total_gpu_seconds": round(lock.total_gpu_seconds or 0.0, 2) if lock else 0.0,
            "gpu": self.monitor.snapshot(),
        }

    @asynccontextmanager
    async def lease(
        self,
        task_id: str,
        kind: str,
        label: str,
        owner: str = "api",
        wait: bool = False,
        on_busy: Any = None,
    ) -> AsyncIterator[GpuLease]:
        if wait:
            lease = await self.wait_acquire(task_id, kind, label, owner)
        else:
            try:
                lease = await self.acquire(task_id, kind, label, owner)
            except GpuBusyError as exc:
                if on_busy is not None:
                    on_busy(exc)
                raise
        async with self.hold(lease):
            yield lease

    @asynccontextmanager
    async def hold(self, lease: GpuLease) -> AsyncIterator[GpuLease]:
        """Keep an already-acquired lease alive with heartbeats, then release it."""
        task_id = lease.task_id
        stop = asyncio.Event()

        async def _beat() -> None:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.heartbeat_s)
                except asyncio.TimeoutError:
                    ok = await self.heartbeat(task_id)
                    if not ok:
                        logger.warning("Lost GPU lease %s", task_id)
                        return

        beat_task = asyncio.create_task(_beat())
        try:
            yield lease
        finally:
            stop.set()
            beat_task.cancel()
            try:
                await beat_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            lease.released = True
            await self.release(task_id)


_scheduler: Optional[GpuScheduler] = None


def get_gpu_scheduler() -> GpuScheduler:
    global _scheduler
    if _scheduler is None:
        from app.db.connection import async_session_maker

        _scheduler = GpuScheduler(async_session_maker)
    return _scheduler


def set_gpu_scheduler(scheduler: GpuScheduler | None) -> None:
    global _scheduler
    _scheduler = scheduler
