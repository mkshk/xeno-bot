from pathlib import Path
from uuid import uuid4

import torch
from diffusers import StableDiffusionPipeline


MODEL_ID = "stable-diffusion-v1-5/stable-diffusion-v1-5"
OUTPUT_DIR = Path(__file__).resolve().parents[2] / "generated"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

_pipeline = None


def get_pipeline():
    global _pipeline

    if _pipeline is None:
        print("Loading Stable Diffusion pipeline...")

        _pipeline = StableDiffusionPipeline.from_pretrained(
            MODEL_ID,
            dtype=torch.float16,
            use_safetensors=True,
        )

        _pipeline.enable_attention_slicing()
        _pipeline.enable_model_cpu_offload()

        print("Stable Diffusion pipeline ready.")

    return _pipeline


def generate_image(
    prompt: str,
    steps: int = 20,
    width: int = 512,
    height: int = 512,
) -> dict:
    if not prompt.strip():
        raise ValueError("Prompt cannot be empty.")

    if not 1 <= steps <= 50:
        raise ValueError("Steps must be between 1 and 50.")

    if not (256 <= width <= 512 and 256 <= height <= 512):
        raise ValueError("Width and height must be between 256 and 512.")

    if width % 8 != 0 or height % 8 != 0:
        raise ValueError("Width and height must be divisible by 8.")

    pipeline = get_pipeline()

    image = pipeline(
        prompt=prompt,
        height=height,
        width=width,
        num_inference_steps=steps,
        guidance_scale=7.5,
    ).images[0]

    filename = f"{uuid4().hex}.png"
    output_path = OUTPUT_DIR / filename

    image.save(output_path)

    return {
        "filename": filename,
        "path": str(output_path),
        "width": width,
        "height": height,
        "prompt": prompt,
    }
