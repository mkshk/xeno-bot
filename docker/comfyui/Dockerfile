# Headless ComfyUI: API-only image/video engine (no GUI, no frontend package).
FROM pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True

ARG COMFYUI_REPO=https://github.com/comfyanonymous/ComfyUI.git
ARG COMFYUI_REF=v0.49.0

WORKDIR /app/ComfyUI

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl ffmpeg git libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Fetch upstream ComfyUI at a pinned release; its source is not vendored in this repo.
RUN git clone --depth 1 --branch "${COMFYUI_REF}" "${COMFYUI_REPO}" /app/ComfyUI \
    && rm -rf /app/ComfyUI/.git

# Drop GUI-only packages (frontend, workflow templates, embedded docs) and torch
# (already provided by the base image). Only the inference engine is installed.
RUN grep -viE '^(comfyui-frontend-package|comfyui-workflow-templates|comfyui-embedded-docs|torch|torchvision|torchaudio)' \
        /app/ComfyUI/requirements.txt > /tmp/comfy-requirements-headless.txt \
    && pip install -r /tmp/comfy-requirements-headless.txt

RUN mkdir -p /app/ComfyUI/models/checkpoints /app/ComfyUI/models/diffusion_models \
        /app/ComfyUI/models/text_encoders /app/ComfyUI/models/vae \
        /app/ComfyUI/models/clip_vision /app/ComfyUI/models/loras \
        /app/ComfyUI/models/upscale_models \
        /data/input /data/output /data/temp /opt/comfy-headless \
    && printf '<!doctype html><title>ComfyUI headless API</title><p>API only</p>\n' > /opt/comfy-headless/index.html

COPY docker/comfyui/entrypoint.sh /usr/local/bin/comfy-entrypoint
RUN chmod +x /usr/local/bin/comfy-entrypoint

EXPOSE 8188

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8188/system_stats', timeout=4)" || exit 1

ENTRYPOINT ["comfy-entrypoint"]
