"""The MCP bridge: tools of local MCP servers as AEL capabilities.

The operator lists servers in the trusted policy:

    [mcp.servers.notes]
    command = ["python", "notes_server.py"]   # started over stdio; never a shell
    env = { NOTES_DIR = "/data/notes" }        # the only variables it gets, with PATH, HOME, LANG
    trust_annotations = false                  # the default: every tool counts as an `external` effect
    effects = { search = "read" }              # the operator's classification wins over everything

`ael mcp sync` starts each server, lists its tools and writes a manifest for it
(`.ael/mcp/<server>.json`). From then on every tool is a capability,
`mcp.<server>.<tool>`, with typed inputs from its JSON Schema, an effect, and
the permission scope `mcp.<server>`. A workflow uses it like any capability, so
it is checked statically, needs the scope granted, and is subject to approvals
and checkpoints.

The manifest pins each tool's input schema by hash. If a server later changes
a tool, calling it fails with `McpContractChanged` until the manifest is synced
again. A server cannot quietly change what a checked workflow does.

Only the stdio transport is supported: local processes, no network. Server
processes run on the host with the user's rights, like any implementation:
configure only servers you trust.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .runtime.errors import CapabilityError

PROTOCOL_VERSION = "2025-06-18"
SERVER_KEYS = {"command", "env", "env_pass", "cwd", "timeout", "trust_annotations", "effects"}
EFFECTS = ("read", "write", "external", "irreversible")
NAME = re.compile(r"^[a-z][a-z0-9_]*$")
BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")


# ---------------------------------------------------------------- configuration


@dataclass(frozen=True)
class ServerConfig:
    name: str
    command: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()
    env_pass: tuple[str, ...] = ()
    cwd: str | None = None
    timeout_ms: int = 60_000
    trust_annotations: bool = False
    effects: tuple[tuple[str, str], ...] = ()

    def environment(self) -> dict[str, str]:
        """What the server process gets: a few basics, the configured values and the named pass-throughs.
        Not the rest of AEL's environment, which may hold secrets the server has no business with."""
        out = {k: os.environ[k] for k in BASE_ENV if k in os.environ}
        out.update({k: os.environ[k] for k in self.env_pass if k in os.environ})
        out.update(dict(self.env))
        return out


@dataclass(frozen=True)
class MCPConfig:
    servers: dict[str, ServerConfig] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict, where: str, base: str, duration: Callable[[Any, str], int]) -> "MCPConfig":
        if not isinstance(data, dict) or set(data) - {"servers"}:
            raise ValueError(f"{where}: [mcp] holds only [mcp.servers.NAME] tables")
        servers = {}
        for name, raw in (data.get("servers") or {}).items():
            at = f"{where}: mcp.servers.{name}"
            if not NAME.match(name):
                raise ValueError(f"{at}: server names are lower_case identifiers")
            if not isinstance(raw, dict):
                raise ValueError(f"{at} must be a table")
            unknown = set(raw) - SERVER_KEYS
            if unknown:
                raise ValueError(f"{at}: unknown keys {', '.join(sorted(unknown))}")
            command = raw.get("command")
            if isinstance(command, str):
                command = [command]
            if not isinstance(command, list) or not command or not all(isinstance(c, str) and c for c in command):
                raise ValueError(f"{at}.command must be a list of strings (the program and its arguments)")
            env = raw.get("env") or {}
            if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
                raise ValueError(f"{at}.env must map names to strings")
            env_pass = raw.get("env_pass") or []
            if not isinstance(env_pass, list) or not all(isinstance(v, str) for v in env_pass):
                raise ValueError(f"{at}.env_pass must be a list of variable names")
            effects = raw.get("effects") or {}
            if not isinstance(effects, dict) or any(v not in EFFECTS for v in effects.values()):
                raise ValueError(f"{at}.effects must map tool names to one of {', '.join(EFFECTS)}")
            trust = raw.get("trust_annotations", False)
            if not isinstance(trust, bool):
                raise ValueError(f"{at}.trust_annotations must be true or false")
            cwd = raw.get("cwd")
            if cwd is not None:
                cwd = cwd if os.path.isabs(os.path.expanduser(cwd)) else os.path.join(base, cwd)
            servers[name] = ServerConfig(
                name, tuple(command), tuple(sorted(env.items())), tuple(env_pass), cwd or base,
                duration(raw["timeout"], f"mcp.servers.{name}.timeout") if "timeout" in raw else 60_000,
                trust, tuple(sorted(effects.items())))
        return cls(servers)

    def describe(self) -> list[str]:
        return [f"mcp server {s.name}: {' '.join(s.command)}" + (" (annotations trusted)" if s.trust_annotations
                                                                  else "") for s in self.servers.values()]


# ---------------------------------------------------------------- client


class MCPError(CapabilityError):
    pass


class Client:
    """One MCP server over stdio: newline-delimited JSON-RPC 2.0. One request at a time."""

    def __init__(self, config: ServerConfig):
        self.config = config
        self.lock = threading.Lock()
        self.next_id = 0
        self.stderr_tail = b""
        try:
            self.proc = subprocess.Popen(list(config.command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, env=config.environment(), cwd=config.cwd)
        except OSError as exc:
            raise MCPError(f"cannot start MCP server {config.name} ({config.command[0]}): {exc.strerror}",
                           type="McpUnavailable", retryable=False) from None
        self.stderr_reader = threading.Thread(target=self._drain_stderr, daemon=True)
        self.stderr_reader.start()
        self.lines: list[bytes] = []
        self.cond = threading.Condition()
        self.closed = False
        threading.Thread(target=self._read, daemon=True).start()
        self.info = self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                                "clientInfo": {"name": "ael", "version": __version__}})
        self.notify("notifications/initialized")
        self.tools: dict[str, dict] | None = None

    def _drain_stderr(self) -> None:
        for chunk in iter(lambda: self.proc.stderr.read(4096), b""):
            self.stderr_tail = (self.stderr_tail + chunk)[-4096:]

    def _read(self) -> None:
        for line in iter(self.proc.stdout.readline, b""):
            with self.cond:
                self.lines.append(line)
                self.cond.notify_all()
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def _send(self, message: dict) -> None:
        try:
            self.proc.stdin.write(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise self._gone() from None

    def _gone(self) -> MCPError:
        try:  # let it finish exiting, so its last words on stderr are in the message
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        self.stderr_reader.join(timeout=1)
        tail = self.stderr_tail.decode("utf-8", "replace").strip()[-500:]
        return MCPError(f"MCP server {self.config.name} stopped" + (f": {tail}" if tail else ""),
                        type="McpUnavailable", retryable=True)

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})})

    def request(self, method: str, params: dict | None = None) -> Any:
        with self.lock:
            self.next_id += 1
            rid = self.next_id
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            deadline = time.monotonic() + self.config.timeout_ms / 1000
            while True:
                with self.cond:
                    while not self.lines and not self.closed:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            self.close()
                            raise MCPError(f"MCP server {self.config.name} did not answer {method} within "
                                           f"{self.config.timeout_ms} ms", type="McpTimeout", retryable=False)
                        self.cond.wait(left)
                    if not self.lines:
                        raise self._gone()
                    line = self.lines.pop(0)
                try:
                    message = json.loads(line)
                except ValueError:
                    continue  # not protocol traffic (servers must not do this; tolerate it)
                if not isinstance(message, dict):
                    continue
                if "method" in message:  # a request or notification from the server
                    if "id" in message:  # sampling, roots, elicitation: AEL offers none
                        self._send({"jsonrpc": "2.0", "id": message["id"],
                                    "error": {"code": -32601, "message": "not supported by AEL"}})
                    continue
                if message.get("id") != rid:
                    continue
                if "error" in message:
                    err = message["error"] or {}
                    raise MCPError(f"MCP server {self.config.name}: {method} failed: {err.get('message', err)}",
                                   type="McpError", retryable=False)
                return message.get("result")

    def list_tools(self) -> dict[str, dict]:
        if self.tools is None:
            tools, cursor = {}, None
            for _ in range(100):
                page = self.request("tools/list", {"cursor": cursor} if cursor else {})
                for tool in page.get("tools", []):
                    tools[tool["name"]] = tool
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            self.tools = tools
        return self.tools

    def call(self, tool: str, arguments: dict) -> dict:
        return self.request("tools/call", {"name": tool, "arguments": arguments})

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait()
        with self.cond:
            self.closed = True
            self.cond.notify_all()


class Pool:
    """One running client per server configuration, for the life of the process."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients: dict[ServerConfig, Client] = {}

    def get(self, config: ServerConfig) -> Client:
        with self.lock:
            client = self.clients.get(config)
            if client is None or client.closed or client.proc.poll() is not None:
                client = self.clients[config] = Client(config)
            return client

    def drop(self, config: ServerConfig) -> None:
        with self.lock:
            client = self.clients.pop(config, None)
        if client is not None:
            client.close()

    def close(self) -> None:
        with self.lock:
            clients, self.clients = list(self.clients.values()), {}
        for client in clients:
            client.close()


POOL = Pool()
atexit.register(POOL.close)


# ---------------------------------------------------------------- tools -> contracts


def schema_hash(tool: dict) -> str:
    return hashlib.sha256(json.dumps(tool.get("inputSchema") or {}, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name)
    s = re.sub(r"[^a-z0-9_]", "_", s.lower()).strip("_")
    s = re.sub(r"_+", "_", s)
    return s if s and s[0].isalpha() else "t_" + s


def type_text(schema: Any, depth: int = 0) -> str:
    """A JSON Schema as an AEL type. Anything this cannot express exactly becomes Any (checked by the server)."""
    if not isinstance(schema, dict) or depth > 6:
        return "Any"
    kind = schema.get("type")
    if isinstance(kind, list):
        kinds = [k for k in kind if k != "null"]
        base = type_text({**schema, "type": kinds[0]}, depth) if len(kinds) == 1 else "Any"
        return base + "?" if "null" in kind and base != "Any" else base
    if "enum" in schema and all(isinstance(v, str) for v in schema["enum"]):
        return "String"
    if kind == "string":
        return "String"
    if kind == "integer":
        return "Int"
    if kind == "number":
        return "Float"
    if kind == "boolean":
        return "Bool"
    if kind == "array":
        return f"List<{type_text(schema.get('items'), depth + 1)}>"
    if kind == "object" and not schema.get("properties") and isinstance(schema.get("additionalProperties"), dict):
        return f"Map<String, {type_text(schema['additionalProperties'], depth + 1)}>"
    return "Any"


def effect_of(tool: dict, config: ServerConfig) -> tuple[str, bool]:
    """(effect, idempotent). The operator's `effects` table wins; annotations count only when trusted;
    otherwise every tool is `external` (by default that needs approval)."""
    name = tool["name"]
    overrides = dict(config.effects)
    hints = tool.get("annotations") or {}
    if name in overrides:
        effect = overrides[name]
        return effect, effect == "read" or bool(config.trust_annotations and hints.get("idempotentHint"))
    if not config.trust_annotations:
        return "external", False
    if hints.get("readOnlyHint"):
        return "read", True
    if hints.get("destructiveHint", True):  # MCP's default for a tool that is not read-only
        return "irreversible", bool(hints.get("idempotentHint"))
    return ("external" if hints.get("openWorldHint", True) else "write"), bool(hints.get("idempotentHint"))


def contract(tool: dict, config: ServerConfig) -> dict:
    schema = tool.get("inputSchema") or {}
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    inputs, names = {}, {}
    for pname, pschema in props.items():
        local = snake(pname)
        while local in inputs:
            local += "_"
        names[local] = pname
        text = type_text(pschema)
        if pname not in required and not text.endswith("?"):
            text += "?"  # optional: the workflow may leave it out, and then it is not sent
        entry: dict[str, Any] = {"type": text}
        if isinstance(pschema, dict) and pschema.get("description"):
            entry["description"] = str(pschema["description"])[:300]
        inputs[local] = entry
    effect, idempotent = effect_of(tool, config)
    description = (tool.get("description") or tool.get("title") or "").strip().replace("\n", " ")
    return {
        "name": f"mcp.{config.name}.{snake(tool['name'])}",
        "version": "1.0.0",
        "description": (description[:400] + f" (MCP tool {tool['name']} of server {config.name})").strip(),
        "input": inputs,
        "output": "McpResult",
        "effect": effect,
        "idempotent": idempotent,
        "permissions": [{"scope": f"mcp.{config.name}"}],
        "timeout": f"{config.timeout_ms}ms",
        "implementation": "ael.capabilities.impl.mcp:call",
        "binding": {"mcp": {"server": config.name, "tool": tool["name"], "args": names,
                            "schema_sha256": schema_hash(tool)}},
    }


def manifest(tools: dict[str, dict], config: ServerConfig) -> dict:
    return {"manifest_version": 1,
            "description": f"MCP server {config.name} ({' '.join(config.command)}), synced by `ael mcp sync`",
            "capabilities": [contract(t, config) for _, t in sorted(tools.items())]}


def manifest_dir(base: str) -> Path:
    return Path(base) / ".ael" / "mcp"


def sync(config: ServerConfig, base: str, pool: Pool = POOL) -> Path:
    pool.drop(config)  # a fresh session: the tool list as the server has it now
    client = pool.get(config)
    tools = client.list_tools()
    target = manifest_dir(base) / f"{config.name}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest(tools, config), indent=2) + "\n", encoding="utf-8")
    return target


# ---------------------------------------------------------------- calling


def call(binding: dict, args: dict, config: ServerConfig, pool: Pool = POOL) -> dict:
    client = pool.get(config)
    tool = client.list_tools().get(binding["tool"])
    if tool is None or schema_hash(tool) != binding["schema_sha256"]:
        what = "no longer offers" if tool is None else "changed the input schema of"
        raise MCPError(f"MCP server {config.name} {what} tool {binding['tool']} since `ael mcp sync`; "
                       "sync again and re-check the workflow", type="McpContractChanged", retryable=False)
    arguments = {binding["args"].get(k, k): v for k, v in args.items() if v is not None}
    try:
        result = client.call(binding["tool"], arguments)
    except MCPError as exc:
        if exc.type in ("McpTimeout", "McpUnavailable"):
            pool.drop(config)
        raise
    content = result.get("content") or []
    text = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    if result.get("isError"):
        raise MCPError(f"MCP tool {binding['tool']} of {config.name} reported an error: {text[:1000]}",
                       type="McpToolError", retryable=False)
    return {"text": text, "structured": result.get("structuredContent"), "content": content}
