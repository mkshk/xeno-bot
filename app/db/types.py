from typing import Any

from pgvector.sqlalchemy import Vector as PGVector
from sqlalchemy import JSON
from sqlalchemy.types import TypeDecorator


class Vector(TypeDecorator):
    """pgvector column on Postgres, JSON list on SQLite (tests only).

    Production always runs on Postgres with the vector extension; SQLite keeps
    the same schema so the API test-suite can run without a database server.
    """

    impl = JSON
    cache_ok = True

    def __init__(self, dim: int):
        super().__init__()
        self.dim = dim

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(PGVector(self.dim))
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value: Any, dialect):
        if value is None:
            return None
        if dialect.name == "postgresql":
            return list(value)
        return [float(x) for x in value]

    def process_result_value(self, value: Any, dialect):
        if value is None:
            return None
        return [float(x) for x in value]
