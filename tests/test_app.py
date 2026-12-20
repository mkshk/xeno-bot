import asyncio
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from app.core.runtime import build_runtime, set_runtime
from app.core.security import create_access_token, decode_access_token, hash_password, verify_password
from app.db.connection import async_session_maker, ensure_gpu_lock_row, init_db
from app.main import app
from app.services.chunking import chunk_text
from app.services.embeddings import EmbeddingError
from app.services.gpu_scheduler import GpuBusyError, GpuScheduler
from app.services.ocr_client import OcrResult
from app.services.workflows import WorkflowRenderer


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


class FailingEmbedder:
    async def embed(self, texts, model_id=None):
        raise EmbeddingError("embedding service unavailable")

    async def embed_query(self, text, model_id=None):
        raise EmbeddingError("embedding service unavailable")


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


async def register(client: httpx.AsyncClient) -> dict[str, str]:
    email = f"{uuid4().hex}@example.com"
    response = await client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "display_name": "Test"},
    )
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def test_auth_register_login_and_me(client):
    email = f"{uuid4().hex}@example.com"
    registered = await client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "display_name": "Test"},
    )
    assert registered.status_code == 201
    login = await client.post("/api/auth/login", json={"email": email, "password": "password123"})
    assert login.status_code == 200
    token = login.json()["access_token"]
    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["email"] == email


async def test_conversation_crud(client):
    headers = await register(client)
    created = await client.post("/api/conversations", headers=headers, json={"title": "Test"})
    assert created.status_code == 201, created.text
    conversation_id = created.json()["id"]
    listed = await client.get("/api/conversations", headers=headers)
    assert listed.status_code == 200 and any(c["id"] == conversation_id for c in listed.json())
    fetched = await client.get(f"/api/conversations/{conversation_id}", headers=headers)
    assert fetched.status_code == 200
    renamed = await client.patch(f"/api/conversations/{conversation_id}", headers=headers, json={"title": "Renamed"})
    assert renamed.status_code == 200 and renamed.json()["title"] == "Renamed"
    deleted = await client.delete(f"/api/conversations/{conversation_id}", headers=headers)
    assert deleted.status_code == 204


async def test_memory_create_search_and_delete(client):
    headers = await register(client)
    created = await client.post("/api/memories", headers=headers, json={"kind": "preference", "content": "I like tea"})
    assert created.status_code == 201, created.text
    memory_id = created.json()["id"]
    listed = await client.get("/api/memories", headers=headers)
    assert listed.status_code == 200 and len(listed.json()) == 1
    searched = await client.post("/api/memories/search", headers=headers, json={"query": "tea"})
    assert searched.status_code == 200 and len(searched.json()) == 1
    deleted = await client.delete(f"/api/memories/{memory_id}", headers=headers)
    assert deleted.status_code == 204
    listed_after = await client.get("/api/memories", headers=headers)
    assert listed_after.json() == []


async def test_embedding_failures_return_503(client, runtime):
    runtime.embedder = FailingEmbedder()
    headers = await register(client)
    created = await client.post("/api/memories", headers=headers, json={"kind": "preference", "content": "I like tea"})
    assert created.status_code == 503
    memory_search = await client.post("/api/memories/search", headers=headers, json={"query": "tea"})
    assert memory_search.status_code == 503
    doc_search = await client.post("/api/documents/search", headers=headers, json={"query": "tea"})
    assert doc_search.status_code == 503


async def test_document_upload_ingest_search_and_delete(client):
    headers = await register(client)
    uploaded = await client.post(
        "/api/documents",
        headers=headers,
        files={"file": ("notes.txt", b"Hello world. Invoice total is 42 dollars.", "text/plain")},
    )
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["id"]
    status_response = None
    for _ in range(50):
        await asyncio.sleep(0.05)
        status_response = await client.get(f"/api/documents/{document_id}", headers=headers)
        if status_response.json()["status"] in ("ready", "failed"):
            break
    assert status_response is not None and status_response.json()["status"] == "ready"
    searched = await client.post("/api/documents/search", headers=headers, json={"query": "invoice total"})
    assert searched.status_code == 200, searched.text
    assert len(searched.json()["results"]) == 1
    assert "Invoice total is 42 dollars." in searched.json()["context"]
    deleted = await client.delete(f"/api/documents/{document_id}", headers=headers)
    assert deleted.status_code == 204
    unsupported = await client.post(
        "/api/documents",
        headers=headers,
        files={"file": ("x.exe", b"MZ", "application/octet-stream")},
    )
    assert unsupported.status_code == 415


async def test_gpu_scheduler_exclusive_lock():
    await init_db()
    async with async_session_maker() as session:
        await ensure_gpu_lock_row(session)
    scheduler = GpuScheduler(async_session_maker, ttl_s=10)
    lease = await scheduler.acquire("task-1", "video", "clip")
    with pytest.raises(GpuBusyError):
        await scheduler.acquire("task-2", "image", "still")
    status = await scheduler.status()
    assert status["locked"] and status["task_id"] == lease.task_id
    assert await scheduler.release("wrong-task") is False
    assert await scheduler.release("task-1", gpu_seconds=1.0) is True
    status_after = await scheduler.status()
    assert status_after["locked"] is False


def test_workflow_templates_render():
    renderer = WorkflowRenderer()
    assert renderer.available()
    for name in renderer.available():
        placeholders = renderer.placeholders(name)
        values = {p: 1 for p in placeholders}
        rendered = renderer.render(name, values)
        assert isinstance(rendered, dict) and rendered


def test_security_and_chunking():
    hashed = hash_password("password123")
    assert verify_password("password123", hashed)
    assert not verify_password("wrong", hashed)
    token = create_access_token("user-1")
    assert decode_access_token(token) == "user-1"
    chunks = chunk_text("# Title\n\n" + ("Sentence one. " * 300) + "\n\n## Section\n\nShort para.")
    assert chunks and all(chunk.content.strip() for chunk in chunks)
