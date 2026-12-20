import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from app.backends.base import BaseBackend
from app.core.config import settings


class ComfyUIBackend(BaseBackend):
    def __init__(self, model_config: dict[str, Any]):
        super().__init__(model_config)
        self.host = settings.comfyui_host
        self.port = settings.comfyui_port
        self.base_url = f"http://{self.host}:{self.port}"
        self.output_dir = settings.generated_dir / "videos"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._loaded = False
        self._workflow = None

    async def generate(self, **kwargs) -> dict[str, Any]:
        prompt = kwargs.get("prompt")
        frames = kwargs.get("frames", 17)
        fps = kwargs.get("fps", 16)
        width = kwargs.get("width", 480)
        height = kwargs.get("height", 272)

        if not prompt or not prompt.strip():
            raise ValueError("Prompt cannot be empty.")

        workflow = await self._get_workflow()
        workflow = self._prepare_workflow(workflow, prompt, frames, fps, width, height)

        job_id = await self._submit_workflow(workflow)
        result = await self._wait_for_completion(job_id)

        return result

    async def _get_workflow(self):
        if self._workflow is None:
            workflow_path = Path(__file__).resolve().parents[2] / "config" / "wan2.1_t2v_workflow.json"
            if not workflow_path.exists():
                raise FileNotFoundError(
                    f"ComfyUI workflow not found: {workflow_path}. "
                    "Please export the Wan 2.1 workflow from ComfyUI and save it here."
                )

            import json
            with open(workflow_path) as f:
                self._workflow = json.load(f)

        return self._workflow

    def _prepare_workflow(self, workflow: dict, prompt: str, frames: int, fps: int, width: int, height: int) -> dict:
        workflow_copy = workflow.copy()

        for node_id, node_data in workflow_copy.items():
            if isinstance(node_data, dict) and "inputs" in node_data:
                inputs = node_data["inputs"]
                if "text" in inputs and isinstance(inputs["text"], str):
                    inputs["text"] = prompt
                if "frames" in inputs:
                    inputs["frames"] = frames
                if "fps" in inputs:
                    inputs["fps"] = fps
                if "width" in inputs:
                    inputs["width"] = width
                if "height" in inputs:
                    inputs["height"] = height

        return workflow_copy

    async def _submit_workflow(self, workflow: dict) -> str:
        url = f"{self.base_url}/prompt"

        payload = {
            "prompt": workflow,
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            result = response.json()
            return result["prompt_id"]

    async def _wait_for_completion(self, job_id: str, timeout: int = 600) -> dict[str, Any]:
        url = f"{self.base_url}/history/{job_id}"
        start_time = asyncio.get_event_loop().time()

        while True:
            if asyncio.get_event_loop().time() - start_time > timeout:
                raise TimeoutError(f"ComfyUI job {job_id} timed out after {timeout}s")

            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.get(url)
                    if response.status_code == 200:
                        history = response.json()
                        if job_id in history:
                            job_data = history[job_id]
                            if job_data.get("status", {}).get("completed", False):
                                outputs = job_data.get("outputs", {})
                                for node_id, node_output in outputs.items():
                                    if "video" in node_output:
                                        video_info = node_output["video"][0]
                                        filename = video_info["filename"]
                                        subfolder = video_info.get("subfolder", "")
                                        file_type = video_info.get("type", "webm")

                                        if subfolder:
                                            output_path = str(self.output_dir / subfolder / filename)
                                        else:
                                            output_path = str(self.output_dir / filename)

                                        return {
                                            "filename": filename,
                                            "path": output_path,
                                            "file_type": file_type,
                                            "job_id": job_id,
                                        }
            except Exception as e:
                print(f"Error checking job status: {e}")

            await asyncio.sleep(2)

    async def load(self) -> None:
        self._loaded = True

    async def unload(self) -> None:
        self._loaded = False

    def is_loaded(self) -> bool:
        return self._loaded
