"""persist generation job progress

Revision ID: 8c2d4e6f1a3b
Revises: 3f6b2c9d41a7
Create Date: 2026-12-21

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.models import SCHEMA

revision: str = "8c2d4e6f1a3b"
down_revision: str | Sequence[str] | None = "3f6b2c9d41a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    sa.Column("stage", sa.String(48), nullable=True),
    sa.Column("progress", sa.Float(), nullable=True),
    sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
)


def _existing() -> set[str]:
    # The initial revision builds tables from the current models, so on a fresh
    # database these columns already exist.
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns("generation_jobs", schema=SCHEMA)}


def upgrade() -> None:
    existing = _existing()
    for column in COLUMNS:
        if column.name not in existing:
            op.add_column("generation_jobs", column.copy(), schema=SCHEMA)


def downgrade() -> None:
    existing = _existing()
    for column in COLUMNS:
        if column.name in existing:
            op.drop_column("generation_jobs", column.name, schema=SCHEMA)
