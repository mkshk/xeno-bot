import os

import tempfile

# A file-backed SQLite DB (not :memory:) so that a connection invalidated by a
# cancelled task reconnects to the same tables.
_TEST_DB_DIR = tempfile.mkdtemp(prefix="xeno-tests-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TEST_DB_DIR}/test.db"
os.environ["APP_ENV"] = "test"
os.environ["JWT_SECRET"] = "test-secret-key-that-is-long-enough-32bytes"
os.environ["OLLAMA_WARMUP"] = "false"  # tests enable the warmer explicitly

import httpx  # noqa: E402
import pytest_asyncio  # noqa: E402

from app.core.runtime import build_runtime, set_runtime  # noqa: E402
from app.db.connection import async_session_maker, ensure_gpu_lock_row, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.services.ocr_client import OcrResult  # noqa: E402


class FakeStorage:
    def __init__(self):
        self.objects = {}

    async def put_bytes(self, key, data, content_type="application/octet-stream"):
        self.objects[key] = (data, content_type)
        return key

    async def get_bytes(self, key):
        if key not in self.objects:
            raise FileNotFoundError(key)
        return self.objects[key][0]

    async def delete(self, key):
        self.objects.pop(key, None)

    async def health(self):
        return True


class FakeOcr:
    async def parse(self, data, filename, content_type="application/octet-stream"):
        return OcrResult(text="Invoice total is 42 dollars.", pages=1, engine="fake")

    async def health(self):
        return True


class FakeEmbedder:
    async def embed(self, texts, model_id=None):
        return [[1.0] + [0.0] * 1023 for _ in texts]

    async def embed_query(self, text, model_id=None):
        return [1.0] + [0.0] * 1023



@pytest_asyncio.fixture
async def runtime():
    await init_db()
    async with async_session_maker() as session:
        await ensure_gpu_lock_row(session)
    rt = build_runtime(async_session_maker, storage=FakeStorage(), ocr=FakeOcr())
    rt.embedder = FakeEmbedder()
    set_runtime(rt)
    yield rt
    await rt.shutdown()


@pytest_asyncio.fixture
async def client(runtime):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
