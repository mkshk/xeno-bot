"""Directory watching: run a workflow once for every new or changed file. Used by `ael watch`.

Polling, standard library only. A file is handed over when it has stopped
changing: its size and modification time are the same as at the previous
poll, or it was last modified at least `settle` seconds ago. Content that was
already processed (same SHA-256) is not processed again, so renaming or
touching a file does nothing, and nor does restarting the watcher. A file
whose run failed is not retried until its content changes. Temporary and
hidden files (`.part`, `.tmp`, `.crdownload`, `~`, dot files) are skipped.

State is a JSON file per watch (directory, workflow and input), written
atomically under `.ael/watch/`. The runs themselves are ordinary stored runs.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SKIP_SUFFIXES = (".part", ".tmp", ".crdownload", ".partial", ".swp", "~")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Watcher:
    directory: Path
    state_path: Path
    pattern: str = "*"
    recursive: bool = False
    settle_s: float = 2.0
    clock: Callable[[], float] = time.time
    previous: dict[str, tuple[int, int]] = field(default_factory=dict)  # last poll: rel -> (size, mtime_ns)

    def __post_init__(self) -> None:
        self.directory = Path(self.directory).resolve()
        self.state = self._load()

    # ------------------------------------------------------------ state
    def _load(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("files"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"version": 1, "directory": str(self.directory), "files": {}}

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.state_path)

    # ------------------------------------------------------------ polling
    def files(self) -> list[Path]:
        found = []
        walker = os.walk(self.directory) if self.recursive else [(str(self.directory), [], os.listdir(self.directory))]
        for root, dirs, names in walker:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in names:
                if name.startswith(".") or name.endswith(SKIP_SUFFIXES) or not fnmatch.fnmatch(name, self.pattern):
                    continue
                path = Path(root) / name
                if path.is_file() and not path.is_symlink():
                    found.append(path)
        return sorted(found)

    def poll(self) -> list[tuple[Path, dict]]:
        """Files that are ready (settled, and not processed with this content before), each with its
        fingerprint, taken now: a workflow may move or delete the file it is given."""
        ready, current = [], {}
        now = self.clock()
        for path in self.files():
            try:
                st = path.stat()
            except OSError:
                continue  # gone between listing and stat
            rel = str(path.relative_to(self.directory))
            sig = (st.st_size, st.st_mtime_ns)
            current[rel] = sig
            settled = self.previous.get(rel) == sig or now - st.st_mtime >= self.settle_s
            if not settled:
                continue
            known = self.state["files"].get(rel)
            if known and (known["size"], known["mtime_ns"]) == sig:
                continue  # unchanged since it was handled
            digest = sha256(path)
            if known and known["sha256"] == digest:
                known["size"], known["mtime_ns"] = sig  # touched, not changed
                continue
            ready.append((path, {"size": sig[0], "mtime_ns": sig[1], "sha256": digest}))
        self.previous = current
        return ready

    def record(self, path: Path, fingerprint: dict, run_id: str | None, status: str) -> None:
        self.state["files"][str(path.relative_to(self.directory))] = {
            **fingerprint, "run_id": run_id, "status": status, "at": round(self.clock(), 3)}
        self._save()


def state_path(base: Path, directory: Path, workflow_file: str, workflow: str, input_name: str) -> Path:
    key = "\0".join([str(Path(directory).resolve()), str(Path(workflow_file).resolve()), workflow, input_name])
    return Path(base) / ".ael" / "watch" / (hashlib.sha256(key.encode()).hexdigest()[:16] + ".json")
