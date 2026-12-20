import mimetypes
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, DbSession
from app.core.config import settings
from app.core.runtime import Runtime, get_runtime
from app.db.models import Document
from app.services.storage import ObjectStorage

router = APIRouter(prefix="/api/files", tags=["files"])

ALLOWED_UPLOAD_PREFIXES = ("uploads/", "outputs/", "documents/")


def _safe_name(filename: str) -> str:
    base = (filename or "file").replace("\\", "/").split("/")[-1]
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in base).strip("._") or "file"
    return cleaned[-100:]


@router.post("/upload")
async def upload_file(
    user: CurrentUser,
    runtime: Runtime = Depends(get_runtime),
    file: UploadFile = File(...),
) -> dict[str, Any]:
    filename = _safe_name(file.filename or "image.png")
    content_type = (file.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream").lower()
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=415, detail="Only image uploads are supported here")
    data = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"File larger than {settings.max_upload_mb} MB")
    key = f"uploads/{user.id}/{uuid4().hex}_{filename}"
    await runtime.storage.put_bytes(key, data, content_type)
    return {"key": key, "filename": filename, "content_type": content_type, "size_bytes": len(data), "url": f"/api/files/{key}"}


@router.get("/{key:path}")
async def get_file(key: str, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)):
    allowed = key.startswith(ALLOWED_UPLOAD_PREFIXES) and key.split("/")[1:2] == [str(user.id)]
    if not allowed:
        doc = (
            await session.execute(select(Document).where(Document.user_id == user.id, Document.s3_key == key))
        ).scalars().first()
        allowed = doc is not None
    if not allowed:
        raise HTTPException(status_code=404, detail="File not found")
    try:
        data = await runtime.storage.get_bytes(key)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Storage error: {exc}")
    media = mimetypes.guess_type(key)[0] or "application/octet-stream"
    return Response(content=data, media_type=media, headers={"Cache-Control": "private, max-age=600"})
