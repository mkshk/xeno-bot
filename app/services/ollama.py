import httpx

from app.core.config import settings


async def generate(
    prompt: str,
    model: str = "qwen3:4b",
) -> dict:
    url = f"{settings.ollama_base_url}/api/generate"

    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
    }

    async with httpx.AsyncClient(timeout=300.0) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        return response.json()
