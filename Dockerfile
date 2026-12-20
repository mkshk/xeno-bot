FROM nvidia/cuda:12.1.0-runtime-ubuntu22.04

WORKDIR /app

# Install Python
RUN apt-get update && apt-get install -y \
    python3.12 \
    python3-pip \
    python3.12-venv \
    curl \
    git \
    && rm -rf /var/lib/apt/lists/*

# Install system dependencies for PyTorch and image processing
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

# Install PyTorch with CUDA support first
RUN pip3 install --no-cache-dir \
    torch==2.5.1 \
    torchvision==0.20.1 \
    torchaudio==2.5.1 \
    --index-url https://download.pytorch.org/whl/cu121

# Install other Python dependencies
RUN pip3 install --no-cache-dir -r requirements.txt

# Copy application
COPY app ./app
COPY config ./config
COPY migrations ./migrations
COPY alembic.ini .

# Create generated directory
RUN mkdir -p /app/generated

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=5 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run migrations on startup
RUN echo "#!/bin/bash\nalembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000" > /app/start.sh && chmod +x /app/start.sh

CMD ["/app/start.sh"]
