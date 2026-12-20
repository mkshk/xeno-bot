FROM nvidia/cuda:12.1.0-runtime-ubuntu22.04

WORKDIR /app/ComfyUI

# Install Python
RUN apt-get update && apt-get install -y \
    python3.12 \
    python3-pip \
    python3.12-venv \
    git \
    curl \
    wget \
    && rm -rf /var/lib/apt/lists/*

# Install system dependencies for ComfyUI
RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender-dev \
    libgomp1 \
    libgl1-mesa-glx \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements
COPY requirements.txt .

# Install Python dependencies
RUN pip3 install --no-cache-dir -r requirements.txt

# Copy ComfyUI application
COPY . .

# Create necessary directories
RUN mkdir -p models/checkpoints \
    models/vae \
    models/lora \
    models/embeddings \
    models/diffusion_models \
    models/text_encoders \
    output \
    input \
    user/default

# Expose port
EXPOSE 8188

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=5 \
    CMD curl -f http://localhost:8188/system_stats || exit 1

# Run ComfyUI
CMD ["python3", "main.py", "--listen", "0.0.0.0", "--port", "8188"]
