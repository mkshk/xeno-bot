"""Capability contracts and manifest files.

A capability is described by data, never by code in the compiler: name,
semantic version, typed inputs and output (in AEL type syntax), effect class,
idempotency, the permission scopes it needs, a default timeout and the
resources it occupies. Manifests are JSON; see docs/CAPABILITIES.md.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import types as ty
from ..diagnostics import CompileError
from ..lexer import T, tokenize
from ..parser import parse_type

MANIFEST_VERSION = 1
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
SCOPE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


class ManifestError(Exception):
    def __init__(self, source: str, message: str):
        super().__init__(f"{source}: {message}")
        self.source = source
        self.message = message


@dataclass(frozen=True)
class Param:
    name: str
    type: ty.Type
    type_text: str
    required: bool
    default: Any = None
    description: str = ""


@dataclass(frozen=True)
class PermissionReq:
    """The capability needs `scope`; `target` names the input holding the resource (e.g. a path)."""

    scope: str
    target: str | None = None


@dataclass
class CapabilitySpec:
    name: str
    version: str
    description: str
    inputs: dict[str, Param]
    output: ty.Type
    output_text: str
    effect: str = "read"
    idempotent: bool = True
    permissions: list[PermissionReq] = field(default_factory=list)
    timeout_ms: int | None = None
    resources: list[str] = field(default_factory=list)
    output_from_arg: str | None = None  # output type is the schema passed in this argument
    implementation: str | None = None  # "module:function"; bound by the runtime
    binding: dict | None = None  # data for the implementation (e.g. the MCP server and tool); in ctx.contract
    source: str = ""

    @property
    def major(self) -> int:
        return int(self.version.split(".")[0])

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "input": {
                p.name: {"type": p.type_text, "required": p.required,
                         **({"default": p.default} if not p.required and p.default is not None else {}),
                         **({"description": p.description} if p.description else {})}
                for p in self.inputs.values()
            },
            "output": {"from_arg": self.output_from_arg} if self.output_from_arg else self.output_text,
            "effect": self.effect,
            "idempotent": self.idempotent,
            "permissions": [{"scope": p.scope, **({"target": p.target} if p.target else {})} for p in self.permissions],
            "timeout": f"{self.timeout_ms}ms" if self.timeout_ms is not None else None,
            "resources": self.resources,
            "implementation": self.implementation,
            **({"binding": self.binding} if self.binding else {}),
        }


def _type(text: Any, records: dict[str, ty.Record], source: str, where: str) -> ty.Type:
    if not isinstance(text, str):
        raise ManifestError(source, f"{where}: type must be a string in AEL syntax, e.g. \"List<File>\"")
    try:
        texpr = parse_type(text)
    except CompileError as exc:
        raise ManifestError(source, f"{where}: bad type {text!r}: {exc.diagnostic.message}") from None
    problems: list = []
    t = ty.resolve(texpr, records, problems)
    if problems:
        raise ManifestError(source, f"{where}: {problems[0][0]}")
    return t


def _duration_ms(text: Any, source: str, where: str) -> int:
    try:
        toks = tokenize(str(text))
    except CompileError:
        toks = []
    if len(toks) != 2 or toks[0].kind is not T.DURATION:
        raise ManifestError(source, f"{where}: expected a duration such as \"30s\", got {text!r}")
    return int(toks[0].value)  # type: ignore[arg-type]


def _expect(cond: bool, source: str, message: str) -> None:
    if not cond:
        raise ManifestError(source, message)


def parse_manifest(data: Any, source: str, records: dict[str, ty.Record]) -> tuple[dict[str, ty.Record], list[CapabilitySpec]]:
    """Validate one manifest document. Returns the record types it adds and its capabilities."""
    _expect(isinstance(data, dict), source, "a manifest must be a JSON object")
    _expect(data.get("manifest_version") == MANIFEST_VERSION, source,
            f"manifest_version must be {MANIFEST_VERSION}")
    unknown = set(data) - {"manifest_version", "description", "types", "capabilities"}
    _expect(not unknown, source, f"unknown top-level keys: {', '.join(sorted(unknown))}")

    added: dict[str, ty.Record] = {}
    scope = dict(records)
    for tname, fields in (data.get("types") or {}).items():
        _expect(re.fullmatch(r"[A-Z][A-Za-z0-9]*", tname) is not None, source,
                f"type name {tname!r} must be CamelCase")
        _expect(tname not in scope and tname not in ty.PRIMITIVES and tname not in ty.GENERIC_ARITY, source,
                f"type {tname!r} is defined twice")
        _expect(isinstance(fields, dict) and fields, source, f"type {tname!r} must map field names to types")
        rec = ty.Record(tname, tuple((f, _type(t, scope, source, f"type {tname}.{f}")) for f, t in fields.items()))
        added[tname] = scope[tname] = rec

    specs: list[CapabilitySpec] = []
    caps = data.get("capabilities") or []
    _expect(isinstance(caps, list), source, "capabilities must be a list")
    for raw in caps:
        specs.append(_capability(raw, source, scope))
    return added, specs


ALLOWED_CAP_KEYS = {"name", "version", "description", "input", "output", "effect", "idempotent",
                    "permissions", "timeout", "resources", "implementation", "binding"}


def _capability(raw: Any, source: str, records: dict[str, ty.Record]) -> CapabilitySpec:
    _expect(isinstance(raw, dict), source, "each capability must be an object")
    name = raw.get("name")
    _expect(isinstance(name, str) and NAME_RE.match(name) is not None, source,
            f"capability name {name!r} must be dotted lower_case, e.g. filesystem.read")
    where = f"capability {name}"
    unknown = set(raw) - ALLOWED_CAP_KEYS
    _expect(not unknown, source, f"{where}: unknown keys {', '.join(sorted(unknown))}")
    version = raw.get("version")
    _expect(isinstance(version, str) and VERSION_RE.match(version) is not None, source,
            f"{where}: version must be MAJOR.MINOR.PATCH")
    effect = raw.get("effect", "read")
    _expect(effect in ty.EFFECTS, source, f"{where}: effect must be one of {', '.join(ty.EFFECTS)}")
    idempotent = raw.get("idempotent", effect == "read")
    _expect(isinstance(idempotent, bool), source, f"{where}: idempotent must be true or false")

    inputs: dict[str, Param] = {}
    for pname, pdef in (raw.get("input") or {}).items():
        _expect(re.fullmatch(r"[a-z_][a-z0-9_]*", pname) is not None, source, f"{where}: bad input name {pname!r}")
        if isinstance(pdef, str):
            pdef = {"type": pdef}
        _expect(isinstance(pdef, dict) and "type" in pdef, source, f"{where}.{pname}: needs a type")
        ptype = _type(pdef["type"], records, source, f"{where}.{pname}")
        has_default = "default" in pdef
        optional = ptype.optional or pdef["type"].rstrip().endswith("?")  # `Any?` is Any, but still optional
        inputs[pname] = Param(pname, ptype, pdef["type"], required=not (has_default or optional),
                              default=pdef.get("default"), description=pdef.get("description", ""))

    out = raw.get("output", "Any")
    output_from_arg = None
    if isinstance(out, dict):
        output_from_arg = out.get("from_arg")
        _expect(output_from_arg in inputs and inputs[output_from_arg].type == ty.SCHEMA, source,
                f"{where}: output.from_arg must name an input of type Schema")
        output, output_text = ty.ANY, f"<schema from {output_from_arg}>"
    else:
        output, output_text = _type(out, records, source, f"{where} output"), out

    perms: list[PermissionReq] = []
    for p in raw.get("permissions") or []:
        _expect(isinstance(p, dict) and isinstance(p.get("scope"), str) and SCOPE_RE.match(p["scope"]) is not None,
                source, f"{where}: each permission needs a dotted scope, e.g. {{\"scope\": \"filesystem.read\"}}")
        target = p.get("target")
        _expect(target is None or target in inputs, source, f"{where}: permission target {target!r} is not an input")
        perms.append(PermissionReq(p["scope"], target))
    # Safety invariant: anything with side effects must be gated by a permission scope.
    _expect(effect == "read" or perms, source, f"{where}: a capability with effect '{effect}' must declare permissions")

    binding = raw.get("binding")
    _expect(binding is None or isinstance(binding, dict), source, f"{where}: binding must be an object")
    timeout = raw.get("timeout")
    resources = raw.get("resources") or []
    _expect(isinstance(resources, list) and all(isinstance(r, str) for r in resources), source,
            f"{where}: resources must be a list of names")
    return CapabilitySpec(
        name=name, version=version, description=raw.get("description", ""), inputs=inputs,
        output=output, output_text=output_text, effect=effect, idempotent=idempotent, permissions=perms,
        timeout_ms=_duration_ms(timeout, source, f"{where}.timeout") if timeout is not None else None,
        resources=resources, output_from_arg=output_from_arg, implementation=raw.get("implementation"),
        binding=binding, source=source,
    )


def load_manifest_file(path: Path, records: dict[str, ty.Record]):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManifestError(str(path), f"cannot read: {exc.strerror}") from None
    except json.JSONDecodeError as exc:
        raise ManifestError(str(path), f"invalid JSON at line {exc.lineno}: {exc.msg}") from None
    return parse_manifest(data, str(path), records)
