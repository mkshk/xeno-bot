#!/bin/sh
set -eu

cd /app/ComfyUI
# COMFYUI_EXTRA_ARGS is word-split on purpose, e.g. "--lowvram --reserve-vram 0.5".
# shellcheck disable=SC2086
exec python main.py \
    --listen 0.0.0.0 \
    --port 8188 \
    --front-end-root /opt/comfy-headless \
    --disable-auto-launch \
    --enable-cors-header \
    --input-directory /data/input \
    --output-directory /data/output \
    --temp-directory /data/temp \
    ${COMFYUI_EXTRA_ARGS:-} \
    "$@"
