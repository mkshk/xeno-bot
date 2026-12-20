#!/bin/sh
set -eu

cd /app/ComfyUI
exec python main.py \
    --listen 0.0.0.0 \
    --port 8188 \
    --front-end-root /opt/comfy-headless \
    --disable-auto-launch \
    --enable-cors-header \
    --input-directory /data/input \
    --output-directory /data/output \
    --temp-directory /data/temp \
    "$@"
