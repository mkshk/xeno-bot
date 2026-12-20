import asyncio
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile

app = FastAPI(title="Xeno OCR", version="1.0.0")

_pipeline: Any = None
_pipeline_lock = threading.Lock()
_inference_lock = asyncio.Lock()

MODEL_NAME = os.environ.get("PADDLEOCR_VL_MODEL", "PaddlePaddle/PaddleOCR-VL-1.6")
PIPELINE_VERSION = os.environ.get("PADDLEOCR_VL_PIPELINE_VERSION", "v1.6")
MAX_UPLOAD_MB = int(os.environ.get("OCR_MAX_UPLOAD_MB", "50"))


def _get_pipeline():
    global _pipeline
    with _pipeline_lock:
        if _pipeline is None:
            from paddleocr import PaddleOCRVL

            kwargs: dict[str, Any] = {"pipeline_version": PIPELINE_VERSION}
            if os.environ.get("PADDLEOCR_VL_MODEL"):
                kwargs["model_name"] = MODEL_NAME
            _pipeline = PaddleOCRVL(**kwargs)
        return _pipeline


def _extract_markdown_pages(predictions: list[Any], workdir: Path) -> list[str]:
    """Per-page markdown from PaddleOCR-VL result objects."""
    chunks: list[str] = []
    for index, res in enumerate(predictions):
        page_dir = workdir / f"page_{index}"
        page_dir.mkdir(parents=True, exist_ok=True)
        markdown = None
        save_md = getattr(res, "save_to_markdown", None)
        if callable(save_md):
            try:
                save_md(save_path=str(page_dir))
                files = sorted(page_dir.rglob("*.md"))
                if files:
                    markdown = "\n\n".join(p.read_text(encoding="utf-8") for p in files)
            except Exception:  # noqa: BLE001 - fall back to json/attribute below
                markdown = None
        if not markdown:
            md_attr = getattr(res, "markdown", None)
            if isinstance(md_attr, str):
                markdown = md_attr
            elif isinstance(md_attr, dict):
                markdown = md_attr.get("text") or md_attr.get("markdown")
        if not markdown:
            payload = getattr(res, "json", None)
            if callable(payload):
                payload = payload()
            if isinstance(payload, dict):
                result = payload.get("res", payload)
                if isinstance(result, dict):
                    markdown = result.get("markdown_text") or result.get("text")
        chunks.append(str(markdown).strip() if markdown else "")
    return chunks


def parse_document(pipeline: Any, filename: str, data: bytes) -> dict[str, Any]:
    suffix = Path(filename).suffix.lower() or ".png"
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        input_path = workdir / f"input{suffix}"
        input_path.write_bytes(data)
        predictions = list(pipeline.predict(str(input_path)))
        page_texts = _extract_markdown_pages(predictions, workdir / "markdown")
        pages = len(predictions)
        return {
            "text": "\n\n".join(t for t in page_texts if t).strip(),
            "page_texts": page_texts,
            "pages": pages,
            "engine": f"paddleocr-vl-{PIPELINE_VERSION}",
        }


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "model": MODEL_NAME, "pipeline_version": PIPELINE_VERSION, "loaded": _pipeline is not None}


@app.post("/parse")
async def parse(file: UploadFile = File(...)) -> dict[str, Any]:
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"File larger than {MAX_UPLOAD_MB} MB")
    pipeline = await asyncio.to_thread(_get_pipeline)
    async with _inference_lock:
        try:
            return await asyncio.to_thread(parse_document, pipeline, file.filename or "upload.png", data)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"OCR failed: {exc}") from exc
