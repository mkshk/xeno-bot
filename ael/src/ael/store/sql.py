"""SQL stores: SQLite (default) and Postgres share one schema and one set of statements.

JSON values are stored as text so both engines behave identically.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from .base import Store, StoreError, canonical

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS {p}runs (
        run_id TEXT PRIMARY KEY,
        workflow TEXT NOT NULL,
        status TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'run',
        parent_run_id TEXT,
        executions INTEGER NOT NULL DEFAULT 1,
        ir TEXT NOT NULL,
        ir_sha256 TEXT,
        inputs TEXT NOT NULL,
        outputs TEXT,
        error TEXT,
        workdir TEXT NOT NULL,
        policy_source TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS {p}nodes (
        run_id TEXT NOT NULL,
        path TEXT NOT NULL,
        kind TEXT NOT NULL,
        state TEXT NOT NULL,
        call TEXT,
        effect TEXT,
        idempotent INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        args_hash TEXT,
        started_ms REAL,
        finished_ms REAL,
        error TEXT,
        result TEXT,
        execution INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (run_id, path)
    )""",
    """CREATE TABLE IF NOT EXISTS {p}events (
        run_id TEXT NOT NULL,
        execution INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        t_ms REAL NOT NULL,
        event TEXT NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (run_id, execution, seq)
    )""",
    """CREATE TABLE IF NOT EXISTS {p}approvals (
        run_id TEXT NOT NULL,
        path TEXT NOT NULL,
        capability TEXT NOT NULL,
        effect TEXT NOT NULL,
        args TEXT NOT NULL,
        args_hash TEXT NOT NULL,
        reason TEXT,
        status TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        decided_at TEXT,
        decided_by TEXT,
        PRIMARY KEY (run_id, path)
    )""",
    "CREATE INDEX IF NOT EXISTS {i}runs_created ON {p}runs (created_at)",
]

NODE_FIELDS = ("kind", "state", "call", "effect", "idempotent", "attempts", "args_hash", "started_ms", "finished_ms",
               "error", "result", "execution")
JSON_NODE_FIELDS = {"error", "result"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _load(text: str | None) -> Any:
    return None if text is None else json.loads(text)


class _SQLStore(Store):
    placeholder = "?"
    prefix = ""
    index_prefix = ""

    def __init__(self) -> None:
        self.lock = threading.Lock()

    # subclass hooks -------------------------------------------------
    def _execute(self, sql: str, params: tuple = ()) -> list[tuple]:
        raise NotImplementedError

    def _columns(self, sql: str, params: tuple = ()) -> list[dict]:
        raise NotImplementedError

    def _sql(self, sql: str) -> str:
        sql = sql.replace("{p}", self.prefix).replace("{i}", self.index_prefix)
        return sql.replace("?", self.placeholder) if self.placeholder != "?" else sql

    def _init_schema(self) -> None:
        for stmt in SCHEMA:
            self._execute(self._sql(stmt))

    # runs -----------------------------------------------------------
    def begin_run(self, run: dict) -> int:
        with self.lock:
            existing = self._columns(self._sql("SELECT executions FROM {p}runs WHERE run_id = ?"), (run["run_id"],))
            now = _now()
            if existing:
                executions = existing[0]["executions"] + 1
                self._execute(self._sql("UPDATE {p}runs SET status = 'running', executions = ?, error = NULL, "
                                        "policy_source = ?, updated_at = ? WHERE run_id = ?"),
                              (executions, run.get("policy_source"), now, run["run_id"]))
                return executions
            self._execute(self._sql(
                "INSERT INTO {p}runs (run_id, workflow, status, mode, parent_run_id, executions, ir, ir_sha256, inputs, "
                "workdir, policy_source, created_at, updated_at) VALUES (?, ?, 'running', ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)"),
                (run["run_id"], run["workflow"], run.get("mode", "run"), run.get("parent_run_id"),
                 # key order kept: record fields and tool parameters are ordered, and a resumed run must build
                 # the same prompts as the first execution
                 json.dumps(run["ir"], separators=(",", ":"), ensure_ascii=False), run.get("ir_sha256"), canonical(run["inputs"]), run["workdir"],
                 run.get("policy_source"), now, now))
            return 1

    def finish_run(self, run_id: str, status: str, outputs: Any, error: Any) -> None:
        with self.lock:
            self._execute(self._sql("UPDATE {p}runs SET status = ?, outputs = ?, error = ?, updated_at = ? "
                                    "WHERE run_id = ?"),
                          (status, canonical(outputs) if outputs is not None else None,
                           canonical(error) if error is not None else None, _now(), run_id))

    def get_run(self, run_id: str) -> dict | None:
        with self.lock:
            rows = self._columns(self._sql("SELECT * FROM {p}runs WHERE run_id = ?"), (run_id,))
            if not rows and len(run_id) >= 4:  # unique prefix, like git
                rows = self._columns(self._sql("SELECT * FROM {p}runs WHERE run_id LIKE ?"), (run_id + "%",))
                if len(rows) > 1:
                    raise StoreError(f"run id prefix {run_id!r} is ambiguous")
        if not rows:
            return None
        row = rows[0]
        for key in ("ir", "inputs", "outputs", "error"):
            row[key] = _load(row[key])
        return row

    def list_runs(self, limit: int = 20) -> list[dict]:
        with self.lock:
            rows = self._columns(self._sql(
                "SELECT run_id, workflow, status, mode, parent_run_id, executions, created_at, updated_at, error "
                "FROM {p}runs ORDER BY created_at DESC LIMIT ?"), (limit,))
        for row in rows:
            row["error"] = _load(row["error"])
        return rows

    # nodes and events -----------------------------------------------
    def save_node(self, run_id: str, node: dict) -> None:
        values = []
        for f in NODE_FIELDS:
            v = node.get(f)
            if v is None and f in ("attempts", "execution"):
                v = 0 if f == "attempts" else 1
            if f in JSON_NODE_FIELDS:
                v = canonical(v) if v is not None else None
            elif f == "idempotent" and v is not None:
                v = int(bool(v))
            values.append(v)
        cols = ", ".join(NODE_FIELDS)
        marks = ", ".join("?" for _ in NODE_FIELDS)
        updates = ", ".join(f"{f} = excluded.{f}" for f in NODE_FIELDS)
        with self.lock:
            self._execute(self._sql(f"INSERT INTO {{p}}nodes (run_id, path, {cols}) VALUES (?, ?, {marks}) "
                                    f"ON CONFLICT (run_id, path) DO UPDATE SET {updates}"),
                          (run_id, node["path"], *values))

    def nodes(self, run_id: str) -> list[dict]:
        with self.lock:
            rows = self._columns(self._sql("SELECT * FROM {p}nodes WHERE run_id = ? ORDER BY "
                                           "COALESCE(started_ms, 1e18), path"), (run_id,))
        for row in rows:
            for f in JSON_NODE_FIELDS:
                row[f] = _load(row[f])
            if row.get("idempotent") is not None:
                row["idempotent"] = bool(row["idempotent"])
        return rows

    def add_event(self, run_id: str, execution: int, seq: int, event: dict) -> None:
        data = {k: v for k, v in event.items() if k not in ("t_ms", "event")}
        with self.lock:
            self._execute(self._sql("INSERT INTO {p}events (run_id, execution, seq, t_ms, event, data) "
                                    "VALUES (?, ?, ?, ?, ?, ?)"),
                          (run_id, execution, seq, event["t_ms"], event["event"], canonical(data)))

    def events(self, run_id: str) -> list[dict]:
        with self.lock:
            rows = self._columns(self._sql("SELECT execution, seq, t_ms, event, data FROM {p}events "
                                           "WHERE run_id = ? ORDER BY execution, seq"), (run_id,))
        return [{"execution": r["execution"], "t_ms": r["t_ms"], "event": r["event"], **_load(r["data"])}
                for r in rows]

    # approvals ------------------------------------------------------
    def request_approval(self, run_id: str, path: str, request: dict) -> None:
        with self.lock:
            self._execute(self._sql(
                "INSERT INTO {p}approvals AS a (run_id, path, capability, effect, args, args_hash, reason, status, "
                "requested_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?) ON CONFLICT (run_id, path) DO UPDATE SET "
                "capability = excluded.capability, effect = excluded.effect, args = excluded.args, "
                "args_hash = excluded.args_hash, reason = excluded.reason, status = 'pending', "
                "requested_at = excluded.requested_at, decided_at = NULL, decided_by = NULL "
                "WHERE a.args_hash <> excluded.args_hash"),
                (run_id, path, request["capability"], request["effect"], canonical(request.get("args", {})),
                 request["args_hash"], request.get("reason"), _now()))

    def decide(self, run_id: str, path: str, approved: bool, by: str) -> bool:
        with self.lock:
            rows = self._columns(self._sql("SELECT status FROM {p}approvals WHERE run_id = ? AND path = ?"),
                                 (run_id, path))
            if not rows:
                return False
            self._execute(self._sql("UPDATE {p}approvals SET status = ?, decided_at = ?, decided_by = ? "
                                    "WHERE run_id = ? AND path = ?"),
                          ("approved" if approved else "denied", _now(), by, run_id, path))
            return True

    def approval(self, run_id: str, path: str) -> dict | None:
        with self.lock:
            rows = self._columns(self._sql("SELECT * FROM {p}approvals WHERE run_id = ? AND path = ?"),
                                 (run_id, path))
        if not rows:
            return None
        rows[0]["args"] = _load(rows[0]["args"])
        return rows[0]

    def approvals(self, run_id: str | None = None, status: str | None = "pending") -> list[dict]:
        sql, params = "SELECT * FROM {p}approvals WHERE 1 = 1", []
        if run_id is not None:
            sql += " AND run_id = ?"
            params.append(run_id)
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        with self.lock:
            rows = self._columns(self._sql(sql + " ORDER BY requested_at"), tuple(params))
        for row in rows:
            row["args"] = _load(row["args"])
        return rows


class SQLiteStore(_SQLStore):
    def __init__(self, path: str):
        super().__init__()
        self.path = path
        if path != ":memory:":  # results can hold file contents: owner-only when AEL creates the files
            os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        # one connection shared across threads (capability logs may come from worker threads), guarded by a lock
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA synchronous=NORMAL")  # with WAL: safe when the process crashes; a power cut may lose the last few writes
        with self.lock:
            self._init_schema()

    def _execute(self, sql: str, params: tuple = ()) -> list[tuple]:
        return self.conn.execute(sql, params).fetchall()

    def _columns(self, sql: str, params: tuple = ()) -> list[dict]:
        cur = self.conn.execute(sql, params)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    def close(self) -> None:
        self.conn.close()


class PostgresStore(_SQLStore):
    placeholder = "%s"

    def __init__(self, dsn: str, schema: str = "ael"):
        super().__init__()
        try:
            import psycopg
        except ImportError:
            raise StoreError("the Postgres store needs psycopg: pip install 'ael[postgres]'") from None
        if not schema.isidentifier():
            raise StoreError(f"invalid schema name {schema!r}")
        self.prefix = f"{schema}."
        self.index_prefix = f"{schema}_"
        self.conn = psycopg.connect(dsn, autocommit=True)
        with self.lock:
            self._execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            self._init_schema()

    def _sql(self, sql: str) -> str:
        sql = super()._sql(sql)
        return sql.replace("COALESCE(started_ms, 1e18)", "COALESCE(started_ms, 1e18::float8)")

    def _execute(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def _columns(self, sql: str, params: tuple = ()) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            names = [d.name for d in cur.description]
            return [dict(zip(names, row)) for row in cur.fetchall()]

    def close(self) -> None:
        self.conn.close()


def open_store(url: str) -> Store:
    if url.startswith(("postgresql://", "postgres://")):
        schema = "ael"
        if "#schema=" in url:
            url, schema = url.split("#schema=", 1)
        return PostgresStore(url, schema)
    if url.startswith("sqlite:///"):  # sqlite:///relative/path, sqlite:////absolute/path
        url = url[len("sqlite:///"):]
    return SQLiteStore(url)
