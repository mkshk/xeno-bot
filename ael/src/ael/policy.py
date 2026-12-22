"""The trusted runtime policy (`ael.toml`).

The policy is written by the person who runs AEL, never by a workflow. It sets
the most any workflow may be granted, which effects need approval, and limits.
Without a policy file nothing that needs a permission scope can run.

    [permissions]
    "filesystem.read"  = ["./data", "~/Documents"]
    "filesystem.write" = ["./out"]

    [approvals]
    effects      = ["irreversible", "external"]   # default
    capabilities = ["filesystem.write"]           # extra, by name

    [limits]
    max_workers    = 4
    max_iterations = 1000
    max_file_bytes = 10485760
    timeout        = "30m"

    [resources]
    gpu = 1

Relative paths are relative to the directory of the policy file.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

from .lexer import T, tokenize
from .permissions import PermissionSet
from .types import EFFECTS

DEFAULT_APPROVAL_EFFECTS = ("irreversible", "external")
POLICY_FILE = "ael.toml"
LIMIT_KEYS = {"max_workers", "max_iterations", "max_file_bytes", "timeout"}


class PolicyError(Exception):
    pass


@dataclass
class Policy:
    permissions: PermissionSet = field(default_factory=PermissionSet)
    approval_effects: set[str] = field(default_factory=lambda: set(DEFAULT_APPROVAL_EFFECTS))
    approval_capabilities: set[str] = field(default_factory=set)
    max_workers: int = 4
    max_iterations: int = 1000
    max_file_bytes: int = 10 * 1024 * 1024
    timeout_ms: int | None = None
    resources: dict[str, int] = field(default_factory=lambda: {"gpu": 1})
    source: str | None = None
    models: Any = None  # ael.models.ModelConfig, from [models]; None: no model can be called
    sandbox: Any = None  # ael.sandbox.SandboxConfig (defaults unless [sandbox] changes them)
    web: Any = None  # ael.web.WebConfig (defaults unless [web] changes them)
    mcp: Any = None  # ael.mcp.MCPConfig: the MCP servers from [mcp.servers.*]
    browser: Any = None  # ael.browser.BrowserConfig (defaults unless [browser] changes them)
    base: str | None = None  # the policy file's directory (where `.ael/mcp` manifests live)

    def __post_init__(self) -> None:
        from .sandbox import SandboxConfig
        from .web import WebConfig

        if self.sandbox is None:
            self.sandbox = SandboxConfig()
        if self.web is None:
            self.web = WebConfig()
        if self.mcp is None:
            from .mcp import MCPConfig

            self.mcp = MCPConfig()
        if self.browser is None:
            from .browser import BrowserConfig

            self.browser = BrowserConfig()

    @classmethod
    def deny_all(cls) -> "Policy":
        return cls(source=None)

    @classmethod
    def permissive(cls, scopes, approvals: bool = False) -> "Policy":
        """Grant every scope on everything, no approvals. For tests and mock runs only."""
        return cls(PermissionSet.everything(scopes), set(DEFAULT_APPROVAL_EFFECTS) if approvals else set(),
                   source="<permissive>")

    @classmethod
    def load(cls, path: str | Path) -> "Policy":
        path = Path(path)
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise PolicyError(f"{path}: cannot read: {exc.strerror}") from None
        except tomllib.TOMLDecodeError as exc:
            raise PolicyError(f"{path}: invalid TOML: {exc}") from None
        return cls.from_dict(data, base=str(path.resolve().parent), source=str(path))

    @classmethod
    def find(cls, directory: str | Path = ".") -> "Policy":
        """`ael.toml` in `directory` (parents are deliberately not searched); deny-all when there is none."""
        candidate = Path(directory) / POLICY_FILE
        return cls.load(candidate) if candidate.is_file() else cls.deny_all()

    @classmethod
    def from_dict(cls, data: dict, base: str, source: str | None = None) -> "Policy":
        where = source or "policy"
        unknown = set(data) - {"permissions", "approvals", "limits", "resources", "models", "sandbox", "web", "mcp",
                               "browser"}
        if unknown:
            raise PolicyError(f"{where}: unknown sections {', '.join(sorted(unknown))}")
        raw = data.get("permissions", {})
        if not isinstance(raw, dict):
            raise PolicyError(f"{where}: [permissions] must map scopes to lists")
        for scope, values in raw.items():
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise PolicyError(f"{where}: permissions.{scope} must be a list of strings")
        policy = cls(PermissionSet.from_values(raw, base), source=source, base=base)

        approvals = data.get("approvals", {})
        unknown = set(approvals) - {"effects", "capabilities"}
        if unknown:
            raise PolicyError(f"{where}: unknown [approvals] keys {', '.join(sorted(unknown))}")
        if "effects" in approvals:
            effects = approvals["effects"]
            bad = [e for e in effects if e not in EFFECTS]
            if bad or not isinstance(effects, list):
                raise PolicyError(f"{where}: approvals.effects must be a list of {', '.join(EFFECTS)}")
            policy.approval_effects = set(effects)
        policy.approval_capabilities = set(approvals.get("capabilities", []))

        limits = data.get("limits", {})
        unknown = set(limits) - LIMIT_KEYS
        if unknown:
            raise PolicyError(f"{where}: unknown [limits] keys {', '.join(sorted(unknown))}")
        for key in ("max_workers", "max_iterations", "max_file_bytes"):
            if key in limits:
                value = limits[key]
                if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                    raise PolicyError(f"{where}: limits.{key} must be a positive whole number")
                setattr(policy, key, value)
        if "timeout" in limits:
            policy.timeout_ms = _duration(limits["timeout"], where)

        def section_duration(text, key):
            return _duration(text, where, key)

        from .sandbox import SandboxConfig
        from .web import WebConfig

        try:
            if "sandbox" in data:
                policy.sandbox = SandboxConfig.from_dict(data["sandbox"], where, section_duration)
            if "web" in data:
                policy.web = WebConfig.from_dict(data["web"], where, section_duration)
            if "browser" in data:
                from .browser import BrowserConfig

                policy.browser = BrowserConfig.from_dict(data["browser"], where, section_duration)
            if "mcp" in data:
                from .mcp import MCPConfig

                policy.mcp = MCPConfig.from_dict(data["mcp"], where, base, section_duration)
        except ValueError as exc:
            raise PolicyError(str(exc)) from None

        resources = data.get("resources", {})
        for name, count in resources.items():
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                raise PolicyError(f"{where}: resources.{name} must be a positive whole number")
        policy.resources = {"gpu": 1, **resources}

        if "models" in data:
            from .models.config import ModelConfig, ModelConfigError

            def duration(text, at):
                try:
                    return _duration(text, at)
                except PolicyError:
                    return None

            try:
                policy.models = ModelConfig.from_dict(data["models"], where, duration)
            except ModelConfigError as exc:
                raise PolicyError(str(exc)) from None
        return policy

    def needs_approval(self, capability: str, effect: str) -> bool:
        return effect in self.approval_effects or capability in self.approval_capabilities

    def describe(self) -> str:
        lines = [f"policy: {self.source or 'none (nothing that needs a permission can run)'}"]
        for scope, values in self.permissions.to_dict().items():
            lines.append(f"  {scope}: {', '.join(values)}")
        lines.append(f"  approval required for effects: {', '.join(sorted(self.approval_effects)) or 'none'}")
        if self.approval_capabilities:
            lines.append(f"  approval required for: {', '.join(sorted(self.approval_capabilities))}")
        if self.models is None:
            lines.append("  models: none configured (llm.* and data.extract cannot run)")
        else:
            lines.append("  model roles:")
            lines.extend(f"    {line}" for line in self.models.describe())
        if self.permissions.has("code.python"):
            lines.append(f"  {self.sandbox.describe()}")
        if self.permissions.has("web.fetch") or self.permissions.has("web.browse"):
            lines.append(f"  {self.web.describe()}")
        lines.extend(f"  {line}" for line in self.mcp.describe())
        return "\n".join(lines)


def _duration(text, where: str, key: str = "limits.timeout") -> int:
    try:
        toks = tokenize(str(text))
    except Exception:
        toks = []
    if len(toks) != 2 or toks[0].kind is not T.DURATION:
        raise PolicyError(f"{where}: {key} must be a duration such as \"30s\"")
    return int(toks[0].value)


def default_workdir() -> str:
    return os.getcwd()
