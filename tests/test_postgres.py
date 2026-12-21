"""Integration tests against a real PostgreSQL + pgvector.

The rest of the suite runs on SQLite, which cannot exercise the raw pgvector
SQL. Point XENO_TEST_DATABASE_URL at a throwaway database to run these, e.g.
with the stack up:

    docker exec xeno-postgres createdb -U ai_admin xeno_test
    XENO_TEST_DATABASE_URL=postgresql+asyncpg://ai_admin:<POSTGRES_PASSWORD>@127.0.0.1:5432/xeno_test pytest tests/test_postgres.py

The database's `app` schema is dropped and recreated by these tests.
"""
from __future__ import annotations

import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.connection import build_engine, init_db, schema_drift
from app.db.models import SCHEMA, Document, DocumentChunk, Memory, User
from app.services.retrieval import search_document_chunks, search_memory_vectors

DB_URL = os.environ.get("XENO_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DB_URL.startswith("postgresql"), reason="XENO_TEST_DATABASE_URL not set")

DIM = settings.embedding_dim


def _vec(*head: float) -> list[float]:
    return list(head) + [0.0] * (DIM - len(head))


@pytest_asyncio.fixture
async def pg_session():
    engine = build_engine(DB_URL)
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
    await init_db(engine)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def test_schema_matches_models(pg_session):
    assert await schema_drift(pg_session.bind) == []


async def test_vector_search_with_and_without_filters(pg_session):
    user = User(email=f"{uuid4().hex}@example.com", password_hash="x")
    pg_session.add(user)
    await pg_session.flush()
    docs = []
    for i, head in enumerate([(1.0, 0.0), (0.0, 1.0)]):
        doc = Document(user_id=user.id, title=f"d{i}", filename=f"d{i}.txt", s3_key=f"k/{uuid4()}", status="ready")
        pg_session.add(doc)
        await pg_session.flush()
        pg_session.add(DocumentChunk(document_id=doc.id, user_id=user.id, chunk_index=0, content=f"chunk {i}", embedding=_vec(*head)))
        docs.append(doc)
    pg_session.add_all(
        [
            Memory(user_id=user.id, kind="preference", content="likes tea", embedding=_vec(1.0, 0.0)),
            Memory(user_id=user.id, kind="fact", content="lives in Pune", embedding=_vec(0.9, 0.1)),
        ]
    )
    await pg_session.commit()

    query = _vec(1.0, 0.0)
    all_hits = await search_document_chunks(pg_session, user.id, query, top_k=5, min_score=-1.0)
    assert [h["content"] for h in all_hits] == ["chunk 0", "chunk 1"]
    assert all_hits[0]["score"] == pytest.approx(1.0)
    only_second = await search_document_chunks(pg_session, user.id, query, top_k=5, min_score=-1.0, document_ids=[docs[1].id])
    assert [h["content"] for h in only_second] == ["chunk 1"]
    thresholded = await search_document_chunks(pg_session, user.id, query, top_k=5, min_score=0.5)
    assert [h["content"] for h in thresholded] == ["chunk 0"]

    memories = await search_memory_vectors(pg_session, user.id, query, top_k=5, min_score=0.0)
    assert [m["content"] for m in memories] == ["likes tea", "lives in Pune"]
    prefs = await search_memory_vectors(pg_session, user.id, query, top_k=5, min_score=0.0, kinds=["preference"])
    assert [m["content"] for m in prefs] == ["likes tea"]
    other_user = await search_memory_vectors(pg_session, uuid4(), query, top_k=5, min_score=0.0)
    assert other_user == []
