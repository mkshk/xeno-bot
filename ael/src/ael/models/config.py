"""Model roles, from the trusted policy file.

    [models]
    provider = "ollama"                 # or "openai": an OpenAI-compatible local server (llama-server, vLLM, ...)
    url = "http://127.0.0.1:11434"
    options = { num_ctx = 8192 }        # sent with every request, verbatim
    seed = 0
    timeout = "300s"
    max_input_chars = 24000

    [models.roles]
    default = "qwen3.5:9b-q4_K_M"
    embed = { model = "qwen3-embedding:0.6b", options = {} }   # own options replace the shared ones

Workflows name roles (`role: "embed"`), never models or servers: which model
runs, and where, is the operator's decision. Only local and private-network
servers are used unless `allow_remote = true`.
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass, field
from urllib.parse import urlparse

PROVIDERS = ("ollama", "openai")
DEFAULT_URLS = {"ollama": "http://127.0.0.1:11434", "openai": "http://127.0.0.1:8080"}
ROLE_KEYS = {"model", "provider", "url", "options", "think", "max_input_chars", "timeout", "api_key_env"}
MODEL_KEYS = {"provider", "url", "options", "think", "max_input_chars", "timeout", "api_key_env", "allow_remote",
              "seed", "roles"}


class ModelConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Role:
    name: str
    model: str
    provider: str = "ollama"
    url: str = DEFAULT_URLS["ollama"]
    options: dict = field(default_factory=dict)  # provider options sent verbatim (e.g. num_ctx)
    think: bool | None = None  # None: leave the model's default
    max_input_chars: int = 24000
    timeout_s: float = 300.0
    api_key_env: str | None = None  # an environment variable holding a key, for servers that want one

    def describe(self) -> str:
        extra = f", options {self.options}" if self.options else ""
        return f"{self.name} = {self.model}  ({self.provider} at {self.url}{extra})"


@dataclass(frozen=True)
class ModelConfig:
    roles: dict[str, Role] = field(default_factory=dict)
    allow_remote: bool = False
    seed: int = 0

    @classmethod
    def from_dict(cls, data: dict, where: str = "policy", parse_duration=None) -> "ModelConfig":
        if not isinstance(data, dict):
            raise ModelConfigError(f"{where}: [models] must be a table")
        unknown = set(data) - MODEL_KEYS
        if unknown:
            raise ModelConfigError(f"{where}: unknown keys in [models]: {', '.join(sorted(unknown))}")
        base = _role_fields(data, f"{where} [models]", parse_duration)
        roles_raw = data.get("roles", {})
        if not isinstance(roles_raw, dict) or not roles_raw:
            raise ModelConfigError(f"{where}: [models.roles] must name at least one role, e.g. default = \"model\"")
        roles: dict[str, Role] = {}
        for name, raw in roles_raw.items():
            if not name.replace("_", "").isalnum():
                raise ModelConfigError(f"{where}: role names are words, got {name!r}")
            spec = {"model": raw} if isinstance(raw, str) else raw
            if not isinstance(spec, dict):
                raise ModelConfigError(f"{where}: role {name} must be a model name or a table")
            unknown = set(spec) - ROLE_KEYS
            if unknown:
                raise ModelConfigError(f"{where}: unknown keys in role {name}: {', '.join(sorted(unknown))}")
            model = spec.get("model")
            if not isinstance(model, str) or not model:
                raise ModelConfigError(f"{where}: role {name} needs a model")
            own = _role_fields(spec, f"{where} role {name}", parse_duration)
            merged = {**base, **own}  # a role's own options replace the shared ones (they do not merge)
            merged.setdefault("options", {})
            provider = merged.get("provider", "ollama")
            roles[name] = Role(name=name, model=model, provider=provider,
                               url=merged.get("url", DEFAULT_URLS[provider]).rstrip("/"),
                               options=merged["options"], think=merged.get("think"),
                               max_input_chars=merged.get("max_input_chars", 24000),
                               timeout_s=merged.get("timeout_s", 300.0), api_key_env=merged.get("api_key_env"))
        allow_remote = data.get("allow_remote", False)
        seed = data.get("seed", 0)
        if not isinstance(allow_remote, bool):
            raise ModelConfigError(f"{where}: models.allow_remote must be true or false")
        if not isinstance(seed, int) or isinstance(seed, bool):
            raise ModelConfigError(f"{where}: models.seed must be a whole number")
        return cls(roles, allow_remote, seed)

    def role(self, name: str) -> Role:
        from ..runtime.errors import CapabilityError

        if name not in self.roles:
            raise CapabilityError(f"no model role {name!r} in the policy; configured: {', '.join(self.roles)}",
                                  type="ModelUnavailable", retryable=False)
        return self.roles[name]

    def describe(self) -> list[str]:
        lines = [r.describe() for r in self.roles.values()]
        if self.allow_remote:
            lines.append("remote model servers allowed")
        return lines


def _role_fields(data: dict, where: str, parse_duration) -> dict:
    out: dict = {}
    if "provider" in data:
        if data["provider"] not in PROVIDERS:
            raise ModelConfigError(f"{where}: provider must be one of {', '.join(PROVIDERS)}")
        out["provider"] = data["provider"]
    if "url" in data:
        url = data["url"]
        parsed = urlparse(url) if isinstance(url, str) else None
        if parsed is None or parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ModelConfigError(f"{where}: url must be an http(s) URL, got {url!r}")
        out["url"] = url
    if "options" in data:
        if not isinstance(data["options"], dict):
            raise ModelConfigError(f"{where}: options must be a table")
        out["options"] = dict(data["options"])
    if "think" in data:
        if not isinstance(data["think"], bool):
            raise ModelConfigError(f"{where}: think must be true or false")
        out["think"] = data["think"]
    if "max_input_chars" in data:
        n = data["max_input_chars"]
        if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
            raise ModelConfigError(f"{where}: max_input_chars must be a positive whole number")
        out["max_input_chars"] = n
    if "timeout" in data:
        ms = parse_duration(data["timeout"], where) if parse_duration else None
        if not ms:
            raise ModelConfigError(f"{where}: timeout must be a duration such as \"300s\"")
        out["timeout_s"] = ms / 1000
    if "api_key_env" in data:
        if not isinstance(data["api_key_env"], str):
            raise ModelConfigError(f"{where}: api_key_env must name an environment variable")
        out["api_key_env"] = data["api_key_env"]
    return out


def check_local(url: str, allow_remote: bool) -> None:
    """Refuse a model server outside this machine and private networks, unless the policy allows it.

    Resolved at call time, so a name that points somewhere public is caught too."""
    from ..runtime.errors import CapabilityError

    if allow_remote:
        return
    host = urlparse(url).hostname or ""
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except socket.gaierror as exc:
        raise CapabilityError(f"cannot resolve the model server {host!r}: {exc}", type="ModelUnavailable") from None
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if not (ip.is_loopback or ip.is_private or ip.is_link_local):
            raise CapabilityError(f"the model server {url} resolves to {address}, which is not local or private; "
                                  "AEL uses local models only unless the policy sets models.allow_remote = true",
                                  type="RemoteModelRefused", retryable=False)
