FROM nvidia/cuda:12.1.0-runtime-ubuntu22.04

WORKDIR /app/LTX-Video

# Install Python
RUN apt-get update && apt-get install -y \
    python3.12 \
    python3-pip \
    python3.12-venv \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender-dev \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements
COPY pyproject.toml .

# Install Python dependencies
RUN pip3 install --no-cache-dir -e .

# Copy LTX-Video application
COPY . .

# Create output directory
RUN mkdir -p output

# Expose port (if needed for API)
EXPOSE 7860

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=5 \
    CMD curl -f http://localhost:7860/health || exit 1

# Run LTX-Video inference server (if applicable) or keep as model runner
CMD ["python3", "inference.py"]
