import base64

import httpx

from app.core.config import settings


VISION_MODEL = "gemma3:4b"


async def analyze_image(
    image_bytes: bytes,
    prompt: str = "Describe this image in detail.",
    model: str = VISION_MODEL,
) -> str:

    encoded_image = base64.b64encode(image_bytes).decode("utf-8")

    url = f"{settings.ollama_base_url}/api/generate"

    payload = {
        "model": model,
        "prompt": prompt,
        "images": [encoded_image],
        "stream": False,
    }

    async with httpx.AsyncClient(timeout=300.0) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()

        result = response.json()
        return result["response"]
