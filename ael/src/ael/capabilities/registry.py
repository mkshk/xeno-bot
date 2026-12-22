"""The capability registry: every capability contract the compiler knows about.

The registry is assembled from manifest files (the built-in ones shipped in
`ael/capabilities/manifests/`, plus any given with `--manifest` or the
AEL_MANIFEST_PATH environment variable). It answers lookups such as
`filesystem.scan@1`; binding contracts to implementations is the runtime's job.
"""
from __future__ import annotations

import os
from importlib import resources
from pathlib import Path

from .. import types as ty
from .contract import CapabilitySpec, ManifestError, load_manifest_file, parse_manifest

BUILTIN_RECORDS = {"Error": ty.ERROR_RECORD}


class Registry:
    def __init__(self) -> None:
        self.records: dict[str, ty.Record] = dict(BUILTIN_RECORDS)
        self._caps: dict[str, list[CapabilitySpec]] = {}

    # ------------------------------------------------------------ building
    def add_manifest(self, data, source: str) -> None:
        records, specs = parse_manifest(data, source, self.records)
        self._add(records, specs, source)

    def add_manifest_file(self, path: str | Path) -> None:
        path = Path(path)
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
        for f in files:
            records, specs = load_manifest_file(f, self.records)
            self._add(records, specs, str(f))

    def _add(self, records: dict[str, ty.Record], specs: list[CapabilitySpec], source: str) -> None:
        self.records.update(records)
        for spec in specs:
            versions = self._caps.setdefault(spec.name, [])
            if any(v.version == spec.version for v in versions):
                raise ManifestError(source, f"capability {spec.ref} is defined twice")
            versions.append(spec)
            versions.sort(key=lambda s: tuple(int(x) for x in s.version.split(".")))

    @classmethod
    def default(cls, extra: list[str | Path] | None = None) -> "Registry":
        """Built-in manifests, then AEL_MANIFEST_PATH entries, then `extra`."""
        reg = cls()
        pkg = resources.files("ael.capabilities") / "manifests"
        for entry in sorted(pkg.iterdir(), key=lambda e: e.name):
            if entry.name.endswith(".json"):
                import json

                reg.add_manifest(json.loads(entry.read_text(encoding="utf-8")), f"builtin:{entry.name}")
        env = os.environ.get("AEL_MANIFEST_PATH", "")
        for item in [p for p in env.split(os.pathsep) if p] + list(extra or []):
            reg.add_manifest_file(item)
        return reg

    # ------------------------------------------------------------ queries
    def names(self) -> list[str]:
        return sorted(self._caps)

    def all(self) -> list[CapabilitySpec]:
        return [v for name in self.names() for v in self._caps[name]]

    def versions(self, name: str) -> list[CapabilitySpec]:
        return list(self._caps.get(name, []))

    def resolve(self, name: str, pin: str | None = None) -> CapabilitySpec | None:
        """The newest version of `name` matching `pin` ("1", "1.2" or "1.2.3"); None if there is none."""
        versions = self._caps.get(name, [])
        if pin is not None:
            want = pin.split(".")
            versions = [v for v in versions if v.version.split(".")[: len(want)] == want]
        return versions[-1] if versions else None

    def scopes(self) -> set[str]:
        return {p.scope for spec in self.all() for p in spec.permissions}
