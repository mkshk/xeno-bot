import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


class ComfyUIError(RuntimeError):
    pass


class ComfyUITimeout(ComfyUIError):
    pass


# Human-readable stage for the node class ComfyUI reports as executing.
_STAGE_BY_CLASS = (
    (("Loader", "LoadImage", "Load"), "loading models"),
    (("CLIPTextEncode", "TextEncode"), "encoding prompt"),
    (("KSampler", "Sampler", "SamplerCustom"), "sampling"),
    (("VAEDecode", "Decode"), "decoding"),
    (("Save", "Preview", "CreateVideo"), "saving"),
)


def stage_for_class(class_type: str | None) -> str:
    if not class_type:
        return "running"
    for needles, stage in _STAGE_BY_CLASS:
        if any(n in class_type for n in needles):
            return stage
    return "running"


def progress_update(message: dict[str, Any], prompt_id: str, node_types: dict[str, str]) -> Optional[dict[str, Any]]:
    """Translate one ComfyUI websocket event into {stage, progress} for our job.

    Returns None for events about other prompts or ones that carry no news.
    `progress` is the fraction of the current node (sampler steps), or None.
    """
    kind = message.get("type")
    data = message.get("data") or {}
    if data.get("prompt_id") not in (None, prompt_id):
        return None
    if kind == "execution_start" and data.get("prompt_id") == prompt_id:
        return {"stage": "starting", "progress": None}
    if kind == "executing" and data.get("prompt_id") == prompt_id:
        node = data.get("node")
        if node is None:
            return {"stage": "finishing", "progress": None}
        return {"stage": stage_for_class(node_types.get(str(node))), "progress": None}
    if kind == "progress" and data.get("prompt_id") == prompt_id:
        total = data.get("max") or 0
        value = data.get("value") or 0
        if total <= 0:
            return None
        stage = stage_for_class(node_types.get(str(data.get("node"))))
        if stage == "running":
            stage = "sampling"
        return {"stage": f"{stage} {value}/{total}", "progress": max(0.0, min(1.0, value / total))}
    return None


@dataclass
class GeneratedFile:
    filename: str
    subfolder: str
    type: str


class ComfyUIClient:
    """Minimal client for the headless ComfyUI HTTP API (GUI stripped)."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout_s: float | None = None,
        poll_interval_s: float | None = None,
        client_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = (base_url or settings.comfyui_base_url).rstrip("/")
        self.timeout_s = timeout_s or settings.comfyui_timeout_s
        self.poll_interval_s = poll_interval_s or settings.comfyui_poll_interval_s
        self.client_id = client_id or settings.comfyui_client_id
        self._transport = transport

    def _client(self, timeout: float = 60.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base_url, timeout=timeout, transport=self._transport)

    async def health(self) -> bool:
        try:
            async with self._client(timeout=5.0) as client:
                response = await client.get("/system_stats")
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def system_stats(self) -> dict[str, Any]:
        async with self._client(timeout=10.0) as client:
            response = await client.get("/system_stats")
        if response.status_code >= 400:
            raise ComfyUIError(f"ComfyUI system_stats failed: {response.status_code}")
        return response.json()

    async def upload_image(self, data: bytes, filename: str, content_type: str = "image/png") -> str:
        files = {"image": (filename, data, content_type)}
        form = {"overwrite": "true", "type": "input"}
        async with self._client(timeout=60.0) as client:
            response = await client.post("/upload/image", files=files, data=form)
        if response.status_code >= 400:
            raise ComfyUIError(f"ComfyUI upload failed ({response.status_code}): {response.text[:200]}")
        payload = response.json()
        name = payload.get("name")
        if not name:
            raise ComfyUIError("ComfyUI upload response did not include a file name")
        subfolder = payload.get("subfolder") or ""
        return f"{subfolder}/{name}" if subfolder else name

    async def submit(self, workflow: dict[str, Any]) -> str:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                async with self._client(timeout=30.0) as client:
                    response = await client.post("/prompt", json={"prompt": workflow, "client_id": self.client_id})
                if response.status_code == 200:
                    prompt_id = response.json().get("prompt_id")
                    if not prompt_id:
                        raise ComfyUIError("ComfyUI /prompt returned no prompt_id")
                    return prompt_id
                if response.status_code in (400, 422):
                    raise ComfyUIError(f"ComfyUI rejected workflow: {response.text[:500]}")
                last_error = ComfyUIError(f"ComfyUI /prompt returned {response.status_code}: {response.text[:200]}")
            except httpx.HTTPError as exc:
                last_error = exc
            if attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))
        raise ComfyUIError(f"Could not queue workflow on ComfyUI: {last_error}")

    async def wait(self, prompt_id: str, timeout_s: float | None = None) -> dict[str, Any]:
        deadline = time.monotonic() + (timeout_s or self.timeout_s)
        async with self._client(timeout=15.0) as client:
            while time.monotonic() < deadline:
                response = await client.get(f"/history/{prompt_id}")
                if response.status_code == 200:
                    history = response.json()
                    entry = history.get(prompt_id)
                    if entry:
                        status = entry.get("status", {})
                        if status.get("status_str") == "error":
                            messages = status.get("messages", [])
                            raise ComfyUIError(f"ComfyUI execution failed: {messages[-1] if messages else 'unknown error'}")
                        if status.get("completed") or entry.get("outputs"):
                            return entry
                await asyncio.sleep(self.poll_interval_s)
        raise ComfyUITimeout(f"ComfyUI generation {prompt_id} timed out after {timeout_s or self.timeout_s}s")

    @staticmethod
    def extract_files(history_entry: dict[str, Any]) -> list[GeneratedFile]:
        files: list[GeneratedFile] = []
        for node_output in history_entry.get("outputs", {}).values():
            for key in ("images", "gifs", "videos"):
                for item in node_output.get(key, []) or []:
                    filename = item.get("filename")
                    if filename:
                        files.append(
                            GeneratedFile(
                                filename=filename,
                                subfolder=item.get("subfolder", "") or "",
                                type=item.get("type", "output") or "output",
                            )
                        )
        return files

    async def fetch_file(self, file: GeneratedFile) -> bytes:
        params = {"filename": file.filename, "subfolder": file.subfolder, "type": file.type}
        async with self._client(timeout=120.0) as client:
            response = await client.get("/view", params=params)
        if response.status_code >= 400:
            raise ComfyUIError(f"Could not download {file.filename} from ComfyUI: {response.status_code}")
        return response.content

    async def run(self, workflow: dict[str, Any], timeout_s: float | None = None) -> tuple[str, list[GeneratedFile]]:
        prompt_id = await self.submit(workflow)
        entry = await self.wait(prompt_id, timeout_s=timeout_s)
        files = self.extract_files(entry)
        if not files:
            raise ComfyUIError("ComfyUI finished but produced no output files")
        return prompt_id, files

    async def prompt_state(self, prompt_id: str) -> tuple[str, Optional[dict[str, Any]]]:
        """Where a prompt stands: done | error | running | pending | missing.

        For "done" the history entry is returned; for "error" a dict with the message.
        """
        async with self._client(timeout=15.0) as client:
            response = await client.get(f"/history/{prompt_id}")
            if response.status_code == 200:
                entry = response.json().get(prompt_id)
                if entry:
                    status = entry.get("status", {})
                    if status.get("status_str") == "error":
                        messages = status.get("messages", [])
                        return "error", {"message": str(messages[-1]) if messages else "unknown error"}
                    if status.get("completed") or entry.get("outputs"):
                        return "done", entry
            response = await client.get("/queue")
        if response.status_code >= 400:
            raise ComfyUIError(f"ComfyUI /queue failed: {response.status_code}")
        queue = response.json()
        for state, key in (("running", "queue_running"), ("pending", "queue_pending")):
            if any(len(item) > 1 and item[1] == prompt_id for item in queue.get(key, [])):
                return state, None
        return "missing", None

    async def delete_queued(self, prompt_id: str) -> None:
        try:
            async with self._client(timeout=10.0) as client:
                await client.post("/queue", json={"delete": [prompt_id]})
        except httpx.HTTPError as exc:
            logger.warning("ComfyUI queue delete failed: %s", exc)

    async def watch_progress(
        self,
        prompt_id: str,
        node_types: dict[str, str],
        on_update: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        """Stream progress events for prompt_id until cancelled. Best effort:
        connection problems only mean the UI shows less detail."""
        import websockets

        url = self.base_url.replace("http://", "ws://").replace("https://", "wss://") + f"/ws?clientId={self.client_id}"
        while True:
            try:
                async with websockets.connect(url, max_size=None, open_timeout=10) as ws:
                    async for raw in ws:
                        if isinstance(raw, bytes):  # binary preview frames
                            continue
                        try:
                            update = progress_update(json.loads(raw), prompt_id, node_types)
                        except (ValueError, TypeError):
                            continue
                        if update is not None:
                            await on_update(update)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug("ComfyUI progress socket dropped (%s); retrying", exc)
            await asyncio.sleep(2.0)

    async def interrupt(self) -> None:
        try:
            async with self._client(timeout=10.0) as client:
                await client.post("/interrupt")
        except httpx.HTTPError as exc:
            logger.warning("ComfyUI interrupt failed: %s", exc)

    async def free(self, unload_models: bool = True, free_memory: bool = True) -> None:
        try:
            async with self._client(timeout=30.0) as client:
                await client.post("/free", json={"unload_models": unload_models, "free_memory": free_memory})
        except httpx.HTTPError as exc:
            logger.warning("ComfyUI free failed: %s", exc)
