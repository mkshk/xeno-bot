"""initial schema

Revision ID: 3f6b2c9d41a7
Revises:
Create Date: 2026-12-20

"""
from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

from app.db.models import SCHEMA, Base

revision: str = "3f6b2c9d41a7"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
        op.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(bind=bind, checkfirst=True)
    # Singleton row that backs the GPU lock.
    bind.execute(text(f"INSERT INTO {SCHEMA}.gpu_lock (id, tasks_completed, total_gpu_seconds) VALUES (1, 0, 0) ON CONFLICT (id) DO NOTHING"))


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind(), checkfirst=True)
