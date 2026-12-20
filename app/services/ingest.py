import logging
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.models import Document
from app.services.documents import DocumentError, ingest_document
from app.services.embeddings import EmbeddingService
from app.services.gpu_scheduler import GpuBusyError, GpuScheduler
from app.services.ocr_client import OcrClient
from app.services.storage import ObjectStorage

logger = logging.getLogger(__name__)


async def ingest_with_lock(
    scheduler: GpuScheduler,
    session_factory: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    embedder: EmbeddingService,
    ocr: OcrClient,
    document_id: UUID,
) -> None:
    """Background ingestion: wait for the GPU lock, parse/OCR, chunk, embed."""
    lease = None
    try:
        lease = await scheduler.wait_acquire(
            f"ingest-{document_id}",
            "embedding",
            "Document ingestion",
            owner="ingest",
            timeout_s=settings.ingest_lock_wait_s,
        )
    except GpuBusyError:
        async with session_factory() as session:
            doc = await session.get(Document, document_id)
            if doc is not None:
                doc.status = "failed"
                doc.error = "GPU stayed busy, so ingestion was skipped. Use Re-ingest when the GPU is free."
                await session.commit()
        return
    try:
        async with scheduler.hold(lease):
            async with session_factory() as session:
                try:
                    await ingest_document(session, storage, embedder, ocr, document_id)
                except DocumentError as exc:
                    logger.info("Document %s ingestion failed: %s", document_id, exc)
    finally:
        pass
