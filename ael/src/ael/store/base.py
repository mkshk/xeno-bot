"""The store interface. Values are JSON-like; implementations decide how to keep them."""
from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from typing import Any

RUN_STATUSES = ("running", "succeeded", "failed", "cancelled", "waiting")


class StoreError(Exception):
    pass


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def args_hash(args: dict) -> str:
    """Stable fingerprint of a step's arguments, used to match checkpoints and as an idempotency key."""
    return hashlib.sha256(canonical(args).encode("utf-8")).hexdigest()


class Store(ABC):
    # ------------------------------------------------------------ runs
    @abstractmethod
    def begin_run(self, run: dict) -> int:
        """Insert a run, or mark an existing one running again. Returns the execution number (1, 2, ...)."""

    @abstractmethod
    def finish_run(self, run_id: str, status: str, outputs: Any, error: Any) -> None: ...

    @abstractmethod
    def get_run(self, run_id: str) -> dict | None: ...

    @abstractmethod
    def list_runs(self, limit: int = 20) -> list[dict]: ...

    # ------------------------------------------------------------ nodes and events
    @abstractmethod
    def save_node(self, run_id: str, node: dict) -> None:
        """Upsert a node checkpoint: path, kind, state, call, attempts, args_hash, timing, error, result."""

    @abstractmethod
    def nodes(self, run_id: str) -> list[dict]: ...

    @abstractmethod
    def add_event(self, run_id: str, execution: int, seq: int, event: dict) -> None: ...

    @abstractmethod
    def events(self, run_id: str) -> list[dict]: ...

    # ------------------------------------------------------------ approvals
    @abstractmethod
    def request_approval(self, run_id: str, path: str, request: dict) -> None:
        """Record a pending request. An existing decision is kept when `args_hash` is unchanged; a request for
        different arguments resets it to pending (an approval covers exactly the arguments that were shown)."""

    @abstractmethod
    def decide(self, run_id: str, path: str, approved: bool, by: str) -> bool:
        """Approve or deny a request. False if there is no such request."""

    @abstractmethod
    def approval(self, run_id: str, path: str) -> dict | None:
        """The request for one node (status pending, approved or denied), or None."""

    @abstractmethod
    def approvals(self, run_id: str | None = None, status: str | None = "pending") -> list[dict]: ...

    def close(self) -> None:  # pragma: no cover - optional
        pass
