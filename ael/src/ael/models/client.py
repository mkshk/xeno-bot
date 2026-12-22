"""HTTP clients for local model servers: Ollama, and OpenAI-compatible servers (llama-server, vLLM, LM Studio).

Standard library only. Every call sends exactly what the role configures plus
the request itself. Nothing else is sent: in particular no `keep_alive`, and no
context size unless the role sets one. On a server shared with other apps,
a different `num_ctx` would reload their model. Set the role's options to
match what those apps send.
"""
from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from ..runtime.errors import CapabilityError
from .config import Role, check_local

USER_AGENT = "ael-runtime"


@dataclass
class Reply:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    finished: bool  # False when the output was cut off by the token limit
    thinking: str = ""


def _post(role: Role, path: str, body: dict, allow_remote: bool, method: str = "POST") -> dict:
    check_local(role.url, allow_remote)
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if role.api_key_env:
        key = os.environ.get(role.api_key_env)
        if not key:
            raise CapabilityError(f"role {role.name} wants an API key in ${role.api_key_env}, which is not set",
                                  type="ModelUnavailable", retryable=False)
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode("utf-8") if method == "POST" else None
    request = urllib.request.Request(role.url + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=role.timeout_s) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        try:
            detail = json.loads(detail).get("error", detail)
            if isinstance(detail, dict):
                detail = detail.get("message", json.dumps(detail))
        except (ValueError, AttributeError):
            pass
        raise HTTPProblem(exc.code, str(detail)) from None
    except (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise CapabilityError(f"cannot reach the model server at {role.url}: {reason}", type="ModelUnavailable",
                              retryable=True) from None
    try:
        return json.loads(raw)
    except ValueError:
        raise CapabilityError(f"the model server at {role.url} returned something that is not JSON",
                              type="ModelError", retryable=True) from None


class HTTPProblem(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


def _http_error(role: Role, exc: HTTPProblem) -> CapabilityError:
    if exc.status == 404 or "not found" in exc.detail.lower():
        hint = f" (on Ollama: ollama pull {role.model})" if role.provider == "ollama" else ""
        return CapabilityError(f"model {role.model} (role {role.name}) is not available at {role.url}: "
                               f"{exc.detail}{hint}", type="ModelNotFound", retryable=False)
    return CapabilityError(f"the model server rejected the request ({exc.status}): {exc.detail}",
                           type="ModelError", retryable=exc.status >= 500 or exc.status == 429)


def chat(role: Role, messages: list[dict], *, allow_remote: bool, schema: dict | None = None,
         max_tokens: int | None = None, temperature: float = 0.0, seed: int = 0,
         think: bool | None = None) -> Reply:
    think = role.think if think is None else think
    if role.provider == "ollama":
        return _ollama_chat(role, messages, allow_remote, schema, max_tokens, temperature, seed, think)
    return _openai_chat(role, messages, allow_remote, schema, max_tokens, temperature, seed, think)


def _ollama_chat(role, messages, allow_remote, schema, max_tokens, temperature, seed, think) -> Reply:
    options = {**role.options, "temperature": temperature, "seed": seed}
    if max_tokens:
        options["num_predict"] = max_tokens
    body: dict[str, Any] = {"model": role.model, "messages": messages, "stream": False, "options": options}
    if schema is not None:
        body["format"] = schema
    if think is not None:
        body["think"] = think
    try:
        data = _post(role, "/api/chat", body, allow_remote)
    except HTTPProblem as exc:
        if "think" in body and "does not support thinking" in exc.detail:
            body.pop("think")  # a model without a thinking mode: thinking is off anyway
            try:
                data = _post(role, "/api/chat", body, allow_remote)
            except HTTPProblem as again:
                raise _http_error(role, again) from None
        else:
            raise _http_error(role, exc) from None
    message = data.get("message") or {}
    return Reply(text=message.get("content") or "", model=data.get("model", role.model),
                 input_tokens=int(data.get("prompt_eval_count") or 0), output_tokens=int(data.get("eval_count") or 0),
                 finished=data.get("done_reason", "stop") != "length", thinking=message.get("thinking") or "")


def _openai_chat(role, messages, allow_remote, schema, max_tokens, temperature, seed, think) -> Reply:
    body: dict[str, Any] = {"model": role.model, "messages": messages, "temperature": temperature, "seed": seed,
                            **role.options}
    if max_tokens:
        body["max_tokens"] = max_tokens
    if schema is not None:
        body["response_format"] = {"type": "json_schema",
                                   "json_schema": {"name": "result", "schema": schema, "strict": True}}
    if think is not None:
        body.setdefault("chat_template_kwargs", {})["enable_thinking"] = think
    try:
        data = _post(role, "/v1/chat/completions", body, allow_remote)
    except HTTPProblem as exc:
        raise _http_error(role, exc) from None
    try:
        choice = data["choices"][0]
        text = choice["message"].get("content") or ""
    except (KeyError, IndexError, TypeError):
        raise CapabilityError("the model server returned no choices", type="ModelError", retryable=True) from None
    usage = data.get("usage") or {}
    return Reply(text=text, model=data.get("model", role.model), input_tokens=int(usage.get("prompt_tokens") or 0),
                 output_tokens=int(usage.get("completion_tokens") or 0),
                 finished=choice.get("finish_reason", "stop") != "length",
                 thinking=choice["message"].get("reasoning_content") or "")


def embed(role: Role, texts: list[str], *, allow_remote: bool) -> tuple[list[list[float]], str, int]:
    try:
        if role.provider == "ollama":
            body: dict[str, Any] = {"model": role.model, "input": texts, "truncate": False}
            if role.options:
                body["options"] = dict(role.options)
            data = _post(role, "/api/embed", body, allow_remote)
            vectors, used = data.get("embeddings"), int(data.get("prompt_eval_count") or 0)
        else:
            data = _post(role, "/v1/embeddings", {"model": role.model, "input": texts, **role.options}, allow_remote)
            items = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
            vectors = [d.get("embedding") for d in items]
            used = int((data.get("usage") or {}).get("prompt_tokens") or 0)
    except HTTPProblem as exc:
        raise _http_error(role, exc) from None
    if not isinstance(vectors, list) or len(vectors) != len(texts) or not all(
            isinstance(v, list) and v and all(isinstance(x, (int, float)) for x in v) for v in vectors):
        raise CapabilityError(f"the model server returned {len(vectors or [])} embeddings for {len(texts)} texts",
                              type="ModelError", retryable=True)
    return [[float(x) for x in v] for v in vectors], data.get("model", role.model), used


def list_models(role: Role, allow_remote: bool) -> list[str]:
    """Model names the server has (no model is loaded by asking)."""
    try:
        if role.provider == "ollama":
            data = _post(role, "/api/tags", {}, allow_remote, method="GET")
            return [m.get("name", "") for m in data.get("models", [])]
        data = _post(role, "/v1/models", {}, allow_remote, method="GET")
        return [m.get("id", "") for m in data.get("data", [])]
    except HTTPProblem as exc:
        raise _http_error(role, exc) from None
