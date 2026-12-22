"""Run persistence: runs, per-node checkpoints, events and approvals.

    open_store("runs.sqlite3")                       # SQLite (standard library)
    open_store("sqlite:///abs/path/runs.sqlite3")
    open_store("postgresql://user:pw@host/db")       # needs the optional psycopg
"""
from .base import Store, StoreError, args_hash
from .sql import PostgresStore, SQLiteStore, open_store

__all__ = ["Store", "StoreError", "SQLiteStore", "PostgresStore", "open_store", "args_hash"]
