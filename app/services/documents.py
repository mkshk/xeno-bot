import logging
import mimetypes
from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Document, DocumentChunk
from app.services.chunking import chunk_text
from app.services.embeddings import EmbeddingService
from app.services.ocr_client import OcrClient, OcrError
from app.services.retrieval import search_document_chunks
from app.services.storage import ObjectStorage

logger = logging.getLogger(__name__)

TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".log", ".yaml", ".yml", ".html", ".htm"}
OCR_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
TEXT_MIME_PREFIXES = ("text/",)
TEXT_MIME_TYPES = {"application/json", "application/x-yaml", "application/xml"}


class DocumentError(RuntimeError):
    pass


@dataclass
class RetrievedChunk:
    chunk_id: str
    document_id: str
    title: str
    page: Optional[int]
    content: str
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "title": self.title,
            "page": self.page,
            "content": self.content,
            "score": round(self.score, 4),
        }


def is_text_file(filename: str, content_type: str) -> bool:
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in TEXT_EXTENSIONS:
        return True
    if ext in OCR_EXTENSIONS:
        return False
    return content_type.startswith(TEXT_MIME_PREFIXES) or content_type in TEXT_MIME_TYPES


def is_ocr_file(filename: str, content_type: str) -> bool:
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return ext in OCR_EXTENSIONS or content_type == "application/pdf" or content_type.startswith("image/")


async def extract_pages(
    data: bytes,
    filename: str,
    content_type: str,
    ocr: OcrClient,
    force_ocr: bool = False,
) -> tuple[list[tuple[Optional[int], str]], int]:
    """Return [(page_number_or_None, text)] and page count."""
    if not force_ocr and is_text_file(filename, content_type):
        return [(None, data.decode("utf-8", errors="replace"))], 1
    if force_ocr or is_ocr_file(filename, content_type):
        try:
            result = await ocr.parse(data, filename, content_type)
        except OcrError as exc:
            raise DocumentError(f"OCR failed: {exc}") from exc
        if result.page_texts:
            return [(i + 1, page) for i, page in enumerate(result.page_texts)], result.pages or len(result.page_texts)
        return [(None, result.text)], result.pages or 1
    raise DocumentError(f"Unsupported file type: {filename} ({content_type})")


async def ingest_document(
    session: AsyncSession,
    storage: ObjectStorage,
    embedder: EmbeddingService,
    ocr: OcrClient,
    document_id: UUID,
) -> Document:
    document = await session.get(Document, document_id)
    if document is None:
        raise DocumentError("Document not found")
    document.status = "processing"
    document.error = None
    await session.commit()
    try:
        data = await storage.get_bytes(document.s3_key)
        if is_text_file(document.filename, document.content_type) and len(data) > 2_000_000:
            raise DocumentError("Text file is too large (max 2 MB); split it into smaller files")
        pages, page_count = await extract_pages(data, document.filename, document.content_type, ocr)
        chunks: list[Any] = []
        for page_no, page_text in pages:
            for chunk in chunk_text(page_text, page=page_no):
                chunks.append(chunk)
        if not chunks:
            raise DocumentError("No extractable text found in the document")
        if len(chunks) > 2000:
            raise DocumentError(f"Document produced {len(chunks)} chunks (limit 2000); split it first")
        vectors = await embedder.embed([c.content for c in chunks])
        await session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document.id))
        for i, (chunk, vector) in enumerate(zip(chunks, vectors)):
            session.add(
                DocumentChunk(
                    document_id=document.id,
                    user_id=document.user_id,
                    chunk_index=i,
                    content=chunk.content,
                    page=chunk.page,
                    meta={"chars": len(chunk.content)},
                    embedding=vector,
                )
            )
        document.status = "ready"
        document.page_count = page_count
        document.chunk_count = len(chunks)
        document.error = None
        await session.commit()
        await session.refresh(document)
        return document
    except Exception as exc:  # noqa: BLE001 - persist failure state for the UI
        await session.rollback()
        document = await session.get(Document, document_id)
        if document is not None:
            document.status = "failed"
            document.error = str(exc)[:2000]
            await session.commit()
        raise DocumentError(str(exc)) from exc


async def search_documents(
    session: AsyncSession,
    embedder: EmbeddingService,
    user_id: UUID,
    query: str,
    top_k: int | None = None,
    min_score: float | None = None,
    document_ids: Optional[list[UUID]] = None,
) -> list[RetrievedChunk]:
    query = query.strip()
    if not query:
        return []
    query_vector = await embedder.embed_query(query)
    raw = await search_document_chunks(
        session,
        user_id,
        query_vector,
        top_k=top_k or settings.rag_top_k,
        min_score=min_score if min_score is not None else settings.rag_min_score,
        document_ids=document_ids,
    )
    return [RetrievedChunk(**r) for r in raw]


def build_rag_context(chunks: list[RetrievedChunk], max_chars: int | None = None) -> str:
    max_chars = max_chars or settings.max_context_chars
    parts: list[str] = []
    used = 0
    for i, chunk in enumerate(chunks, start=1):
        where = f", page {chunk.page}" if chunk.page else ""
        header = f"[{i}] {chunk.title}{where} (score {chunk.score:.2f})\n"
        body = chunk.content
        block = header + body
        if used + len(block) > max_chars:
            room = max_chars - used - len(header)
            if room < 100:
                break
            block = header + body[:room] + "…"
        parts.append(block)
        used += len(block) + 2
    return "\n\n".join(parts)


async def delete_document(session: AsyncSession, storage: ObjectStorage, user_id: UUID, document_id: UUID) -> bool:
    document = await session.get(Document, document_id)
    if document is None or document.user_id != user_id:
        return False
    key = document.s3_key
    await session.delete(document)
    await session.commit()
    try:
        await storage.delete(key)
    except Exception as exc:  # noqa: BLE001 - DB row already gone; log orphaned object
        logger.warning("Could not delete S3 object %s: %s", key, exc)
    return True


def guess_content_type(filename: str, provided: Optional[str]) -> str:
    if provided and provided != "application/octet-stream":
        return provided
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"
