import re
from dataclasses import dataclass

from app.core.config import settings


@dataclass
class TextChunk:
    content: str
    page: int | None = None
    index: int = 0


_HEADING_RE = re.compile(r"^(#{1,6}\s+.+)$", re.MULTILINE)


def _split_long_block(block: str, limit: int, overlap: int) -> list[str]:
    if len(block) <= limit:
        return [block]
    sentences = re.split(r"(?<=[.!?。！？\n])\s+", block)
    pieces: list[str] = []
    current = ""
    for sentence in sentences:
        if not sentence:
            continue
        if len(current) + len(sentence) + 1 <= limit:
            current = f"{current} {sentence}".strip()
            continue
        if current:
            pieces.append(current)
            tail = current[-overlap:] if overlap > 0 else ""
            current = f"{tail} {sentence}".strip()
        else:
            current = sentence
        while len(current) > limit:
            pieces.append(current[:limit])
            current = current[limit - overlap :] if overlap > 0 else current[limit:]
    if current.strip():
        pieces.append(current.strip())
    return pieces


def chunk_text(text: str, page: int | None = None, chunk_chars: int | None = None, overlap: int | None = None) -> list[TextChunk]:
    chunk_chars = chunk_chars or settings.rag_chunk_chars
    overlap = overlap if overlap is not None else settings.rag_chunk_overlap
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return []

    # Structure-aware pass: headings start new blocks, then paragraphs.
    sections = _HEADING_RE.split(text)
    blocks: list[str] = []
    heading = ""
    for part in sections:
        part = part.strip()
        if not part:
            continue
        if _HEADING_RE.fullmatch(part):
            heading = part
            continue
        body = f"{heading}\n{part}".strip() if heading else part
        heading = ""
        for para in re.split(r"\n\s*\n", body):
            para = para.strip()
            if para:
                blocks.append(para)

    chunks: list[str] = []
    current = ""
    for block in blocks:
        parts = _split_long_block(block, chunk_chars, overlap) if len(block) > chunk_chars else [block]
        for part in parts:
            if not current:
                current = part
            elif len(current) + len(part) + 2 <= chunk_chars:
                current = f"{current}\n\n{part}"
            else:
                chunks.append(current)
                tail = current[-overlap:] if overlap > 0 else ""
                current = f"{tail}\n\n{part}".strip() if tail else part
    if current.strip():
        chunks.append(current.strip())

    return [TextChunk(content=c.strip(), page=page, index=i) for i, c in enumerate(chunks) if c.strip()]
