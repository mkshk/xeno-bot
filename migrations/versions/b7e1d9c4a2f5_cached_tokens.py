"""track prompt-cache hits per model call

Revision ID: b7e1d9c4a2f5
Revises: 8c2d4e6f1a3b
Create Date: 2026-12-22

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.models import SCHEMA

revision: str = "b7e1d9c4a2f5"
down_revision: str | Sequence[str] | None = "8c2d4e6f1a3b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing() -> set[str]:
    # The initial revision builds tables from the current models, so on a fresh
    # database the column already exists.
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns("execution_logs", schema=SCHEMA)}


def upgrade() -> None:
    if "cached_tokens" not in _existing():
        op.add_column("execution_logs", sa.Column("cached_tokens", sa.Integer(), nullable=True), schema=SCHEMA)


def downgrade() -> None:
    if "cached_tokens" in _existing():
        op.drop_column("execution_logs", "cached_tokens", schema=SCHEMA)
