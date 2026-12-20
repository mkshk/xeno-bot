import asyncio
import logging
from typing import Optional
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.core.config import settings

logger = logging.getLogger(__name__)


class StorageError(RuntimeError):
    pass


class ObjectStorage:
    """SeaweedFS S3 gateway client (any S3-compatible store works)."""

    def __init__(
        self,
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        bucket: str | None = None,
        region: str | None = None,
        s3_client=None,
        auto_create_bucket: bool = True,
    ):
        self.endpoint_url = endpoint_url or settings.s3_endpoint_url
        self.bucket = bucket or settings.s3_bucket
        self.region = region or settings.s3_region
        self.auto_create_bucket = auto_create_bucket
        if s3_client is not None:
            self._client = s3_client
        else:
            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint_url,
                aws_access_key_id=access_key or settings.s3_access_key,
                aws_secret_access_key=secret_key or settings.s3_secret_key,
                region_name=self.region,
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 3}),
            )
        self._bucket_checked = False

    async def ensure_bucket(self) -> None:
        if self._bucket_checked:
            return
        await asyncio.to_thread(self._ensure_bucket_sync)
        self._bucket_checked = True

    def _ensure_bucket_sync(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except ClientError:
            try:
                self._client.create_bucket(Bucket=self.bucket)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                    raise StorageError(f"Could not create bucket {self.bucket}: {exc}") from exc

    async def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        await self.ensure_bucket()
        try:
            await asyncio.to_thread(
                self._client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
            )
        except ClientError as exc:
            raise StorageError(f"Upload failed for {key}: {exc}") from exc
        return key

    async def get_bytes(self, key: str) -> bytes:
        await self.ensure_bucket()
        try:
            response = await asyncio.to_thread(self._client.get_object, Bucket=self.bucket, Key=key)
            body = response["Body"]
            return await asyncio.to_thread(body.read)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NotFound"):
                raise FileNotFoundError(key) from exc
            raise StorageError(f"Download failed for {key}: {exc}") from exc

    async def delete(self, key: str) -> None:
        await self.ensure_bucket()
        try:
            await asyncio.to_thread(self._client.delete_object, Bucket=self.bucket, Key=key)
        except ClientError as exc:
            raise StorageError(f"Delete failed for {key}: {exc}") from exc

    async def health(self) -> bool:
        try:
            await asyncio.to_thread(self._client.list_buckets)
            return True
        except Exception as exc:  # noqa: BLE001 - health check never raises
            logger.debug("Storage health failed: %s", exc)
            return False

    @staticmethod
    def build_key(user_id: str, category: str, filename: str) -> str:
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in filename)[-80:] or "file"
        return f"{category}/{user_id}/{uuid4().hex}_{safe}"


_storage: Optional[ObjectStorage] = None


def get_storage() -> ObjectStorage:
    global _storage
    if _storage is None:
        _storage = ObjectStorage()
    return _storage


def set_storage(storage: ObjectStorage | None) -> None:
    global _storage
    _storage = storage
