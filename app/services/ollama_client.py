import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


class OllamaError(RuntimeError):
    pass


def keep_alive_value(value: str | int | None = None) -> str | int:
    """Ollama keep_alive: a duration string ("10m") or seconds; -1 keeps the model loaded."""
    value = settings.ollama_keep_alive if value is None else value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return value


def usage_from(data: dict[str, Any]) -> dict[str, Any]:
    """Token and timing accounting from an Ollama final response, Claude-API style.

    prompt_tokens is the whole prompt; cache_read_tokens were reused from the
    KV/prompt cache (exact prefix match) and input_tokens were processed fresh.
    """
    prompt = int(data.get("prompt_eval_count", 0) or 0)
    cached = min(prompt, int(data.get("prompt_eval_cached_count", 0) or 0))
    output = int(data.get("eval_count", 0) or 0)
    prefill_ns = int(data.get("prompt_eval_duration", 0) or 0)
    decode_ns = int(data.get("eval_duration", 0) or 0)
    fresh = prompt - cached
    return {
        "prompt_tokens": prompt,
        "input_tokens": fresh,
        "cache_read_tokens": cached,
        "output_tokens": output,
        "load_ms": round(int(data.get("load_duration", 0) or 0) / 1e6),
        "prefill_ms": round(prefill_ns / 1e6),
        "decode_ms": round(decode_ns / 1e6),
        "total_ms": round(int(data.get("total_duration", 0) or 0) / 1e6),
        "prefill_tps": round(fresh / (prefill_ns / 1e9), 1) if prefill_ns and fresh else None,
        "decode_tps": round(output / (decode_ns / 1e9), 1) if decode_ns and output else None,
    }


@dataclass
class ChatResult:
    content: str = ""
    thinking: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    done_reason: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


class OllamaClient:
    def __init__(
        self,
        base_url: str | None = None,
        timeout_s: float | None = None,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")
        self.timeout_s = timeout_s or settings.ollama_timeout_s
        self.max_retries = max_retries
        self._transport = transport

    def _client(self, timeout: float | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout or self.timeout_s,
            transport=self._transport,
        )

    async def _request(self, method: str, path: str, json_body: dict[str, Any], timeout: float | None = None) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with self._client(timeout) as client:
                    response = await client.request(method, path, json=json_body)
                if response.status_code >= 500 or response.status_code == 429:
                    raise OllamaError(f"Ollama returned {response.status_code}: {response.text[:300]}")
                if response.status_code >= 400:
                    raise OllamaError(f"Ollama rejected request ({response.status_code}): {response.text[:300]}")
                return response
            except OllamaError as exc:
                if "Ollama rejected request" in str(exc):
                    raise
                last_error = exc
            except httpx.HTTPError as exc:
                last_error = exc
            if attempt < self.max_retries:
                await asyncio.sleep(0.5 * (2**attempt))
        raise OllamaError(f"Ollama request {path} failed after {self.max_retries + 1} attempts: {last_error}")

    async def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        format: dict[str, Any] | str | None = None,
        options: dict[str, Any] | None = None,
        keep_alive: str | int | None = None,
        timeout: float | None = None,
        think: bool | None = None,
    ) -> ChatResult:
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": options or {},
            "keep_alive": keep_alive_value(keep_alive),
        }
        if think is not None:
            body["think"] = think
        if tools:
            body["tools"] = tools
        if format:
            body["format"] = format
        response = await self._request("POST", "/api/chat", body, timeout=timeout)
        data = response.json()
        message = data.get("message", {})
        return ChatResult(
            content=message.get("content", "") or "",
            thinking=message.get("thinking", "") or "",
            tool_calls=message.get("tool_calls", []) or [],
            prompt_tokens=int(data.get("prompt_eval_count", 0) or 0),
            completion_tokens=int(data.get("eval_count", 0) or 0),
            usage=usage_from(data),
            done_reason=data.get("done_reason", ""),
            raw=data,
        )

    async def chat_stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        options: dict[str, Any] | None = None,
        keep_alive: str | int | None = None,
        timeout: float | None = None,
        think: bool | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "options": options or {},
            "keep_alive": keep_alive_value(keep_alive),
        }
        if think is not None:
            body["think"] = think
        async with self._client(timeout) as client:
            async with client.stream("POST", "/api/chat", json=body) as response:
                if response.status_code >= 400:
                    text = (await response.aread()).decode("utf-8", "replace")
                    raise OllamaError(f"Ollama stream failed ({response.status_code}): {text[:300]}")
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    message = chunk.get("message", {})
                    done = bool(chunk.get("done"))
                    event = {
                        "type": "token",
                        "content": message.get("content", "") or "",
                        "thinking": message.get("thinking", "") or "",
                        "done": done,
                        "prompt_tokens": int(chunk.get("prompt_eval_count", 0) or 0),
                        "completion_tokens": int(chunk.get("eval_count", 0) or 0),
                    }
                    if done:
                        event["usage"] = usage_from(chunk)
                    yield event

    async def embed(self, model: str, texts: list[str], timeout: float | None = None) -> list[list[float]]:
        if not texts:
            return []
        response = await self._request(
            "POST",
            "/api/embed",
            {"model": model, "input": texts, "keep_alive": keep_alive_value()},
            timeout=timeout or 120.0,
        )
        data = response.json()
        embeddings = data.get("embeddings")
        if not embeddings:
            raise OllamaError(f"Ollama returned no embeddings for model {model}")
        return [[float(x) for x in vec] for vec in embeddings]

    async def generate(
        self,
        model: str,
        prompt: str,
        format: dict[str, Any] | str | None = None,
        images: list[bytes] | None = None,
        options: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> ChatResult:
        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": options or {},
        }
        if format:
            body["format"] = format
        if images:
            body["images"] = [base64.b64encode(img).decode("ascii") for img in images]
        response = await self._request("POST", "/api/generate", body, timeout=timeout)
        data = response.json()
        return ChatResult(
            content=data.get("response", "") or "",
            prompt_tokens=int(data.get("prompt_eval_count", 0) or 0),
            completion_tokens=int(data.get("eval_count", 0) or 0),
            raw=data,
        )

    async def list_models(self) -> list[dict[str, Any]]:
        try:
            async with self._client(timeout=10.0) as client:
                response = await client.get("/api/tags")
            response.raise_for_status()
            return response.json().get("models", [])
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Could not list Ollama models: %s", exc)
            return []

    async def loaded_models(self) -> list[str]:
        """Names of the models currently resident (GET /api/ps); [] if Ollama is unreachable."""
        try:
            async with self._client(timeout=10.0) as client:
                response = await client.get("/api/ps")
            if response.status_code == 200:
                return [n for m in response.json().get("models", []) if (n := m.get("name") or m.get("model"))]
        except (httpx.HTTPError, ValueError):
            pass
        return []

    async def preload(
        self, model: str, embedding: bool = False, num_ctx: int | None = None, timeout: float | None = None
    ) -> None:
        """Load a model onto the GPU without generating anything, kept for keep_alive.

        num_ctx must match what real requests send, or the first one reloads the model.
        """
        if embedding:
            body: dict[str, Any] = {"model": model, "input": ["warmup"], "keep_alive": keep_alive_value()}
            await self._request("POST", "/api/embed", body, timeout=timeout or 300.0)
        else:
            body = {"model": model, "keep_alive": keep_alive_value()}
            if num_ctx:
                body["options"] = {"num_ctx": num_ctx}
            await self._request("POST", "/api/generate", body, timeout=timeout or 300.0)

    async def unload_all(self) -> list[str]:
        """Drop every loaded model so ComfyUI can use the full GPU; returns what was resident."""
        names = await self.loaded_models()
        for name in names:
            try:
                await self._request(
                    "POST",
                    "/api/generate",
                    {"model": name, "prompt": "", "stream": False, "keep_alive": 0, "options": {"num_predict": 0}},
                    timeout=15.0,
                )
            except OllamaError as exc:
                logger.debug("Unloading %s failed: %s", name, exc)
        return names

    async def health(self) -> bool:
        try:
            async with self._client(timeout=5.0) as client:
                response = await client.get("/api/tags")
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    def installed_names(self, models: list[dict[str, Any]]) -> set[str]:
        names: set[str] = set()
        for entry in models:
            name = entry.get("name") or entry.get("model")
            if name:
                names.add(name)
                if name.endswith(":latest"):
                    names.add(name.removesuffix(":latest"))
        return names
