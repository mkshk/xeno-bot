import logging
from dataclasses import dataclass

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


class OcrError(RuntimeError):
    pass


@dataclass
class OcrResult:
    text: str
    pages: int
    engine: str
    page_texts: list[str] | None = None


class OcrClient:
    def __init__(self, base_url: str | None = None, timeout_s: float | None = None, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = (base_url or settings.ocr_service_url).rstrip("/")
        self.timeout_s = timeout_s or settings.ocr_timeout_s
        self._transport = transport

    async def parse(self, data: bytes, filename: str, content_type: str = "application/octet-stream") -> OcrResult:
        files = {"file": (filename, data, content_type)}
        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout_s, transport=self._transport) as client:
                response = await client.post("/parse", files=files)
        except httpx.HTTPError as exc:
            raise OcrError(f"OCR service unreachable at {self.base_url}: {exc}") from exc
        if response.status_code >= 400:
            raise OcrError(f"OCR service failed ({response.status_code}): {response.text[:300]}")
        payload = response.json()
        text = payload.get("text")
        if text is None:
            raise OcrError("OCR service returned no text field")
        page_texts = payload.get("page_texts")
        return OcrResult(
            text=text,
            pages=int(payload.get("pages", 0) or 0),
            engine=payload.get("engine", "paddleocr-vl"),
            page_texts=[str(p) for p in page_texts] if isinstance(page_texts, list) else None,
        )

    async def health(self) -> bool:
        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=5.0, transport=self._transport) as client:
                response = await client.get("/health")
            return response.status_code == 200
        except httpx.HTTPError:
            return False
