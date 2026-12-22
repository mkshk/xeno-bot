from collections.abc import AsyncIterator

from sqlalchemy import event, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.models import Base, SCHEMA


def build_engine(database_url: str | None = None) -> AsyncEngine:
    url = database_url or settings.database_url
    if url.startswith("sqlite"):
        db_path = url.split(":///", 1)[1] if ":///" in url else ""
        in_memory = db_path in ("", ":memory:")
        # An in-memory DB exists per connection, so it must be a single shared
        # connection (StaticPool). A file DB gets a real pool: like Postgres,
        # each concurrent session has its own connection and transaction.
        engine = create_async_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 30},
            **({"poolclass": StaticPool} if in_memory else {}),
        )

        # SQLite has no schemas: attach a database named like the schema. For a
        # file DB use a sibling file so every pooled connection sees it.
        attach_target = ":memory:" if in_memory else f"{db_path}-{SCHEMA}.db"

        @event.listens_for(engine.sync_engine, "connect")
        def _attach_schema(dbapi_conn, _record):
            dbapi_conn.execute(f"ATTACH DATABASE '{attach_target}' AS {SCHEMA}")
            # SQLite only backs tests/dev: durability is not needed, and fsync on
            # every commit makes timing-sensitive tests crawl on a busy disk.
            # WAL lets readers run alongside a writer; busy_timeout makes
            # concurrent writers wait for each other instead of failing.
            dbapi_conn.execute("PRAGMA busy_timeout=30000")
            for db in ("main", SCHEMA):
                dbapi_conn.execute(f"PRAGMA {db}.synchronous=OFF")
                if not in_memory:
                    dbapi_conn.execute(f"PRAGMA {db}.journal_mode=WAL")
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

        return engine
    return create_async_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=20)


engine = build_engine()
async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    async with async_session_maker() as session:
        yield session


async def init_db(target_engine: AsyncEngine | None = None) -> None:
    eng = target_engine or engine
    async with eng.begin() as conn:
        if eng.dialect.name == "postgresql":
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)


async def schema_drift(target_engine: AsyncEngine | None = None) -> list[str]:
    """Columns the models expect but the database lacks.

    The initial migration uses create_all(checkfirst=True), so tables left over
    from an older schema are silently kept; this turns that into a clear error
    at startup instead of a 500 on the first insert.
    """
    eng = target_engine or engine

    def _diff(sync_conn) -> list[str]:
        insp = inspect(sync_conn)
        problems: list[str] = []
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name, schema=table.schema):
                problems.append(f"missing table {table.schema}.{table.name}")
                continue
            existing = {c["name"] for c in insp.get_columns(table.name, schema=table.schema)}
            for column in table.columns:
                if column.name not in existing:
                    problems.append(f"{table.schema}.{table.name} lacks column {column.name}")
        return problems

    async with eng.connect() as conn:
        return await conn.run_sync(_diff)


async def ensure_gpu_lock_row(session: AsyncSession) -> None:
    from app.db.models import GPULock

    row = await session.get(GPULock, 1)
    if row is None:
        session.add(GPULock(id=1))
        await session.commit()
