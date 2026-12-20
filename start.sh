#!/bin/bash

# AI Server Startup Script
# This script starts all services using Docker Compose

set -e

echo "Starting AI Server Stack..."

# Check if Docker is running
if ! docker info > /dev/null 2>&1; then
    echo "Error: Docker is not running. Please start Docker first."
    exit 1
fi

# Check if NVIDIA Docker runtime is available
if ! docker info | grep -q "nvidia"; then
    echo "Warning: NVIDIA Docker runtime not detected. GPU acceleration may not work."
    echo "Ensure you have nvidia-docker2 installed and configured."
fi

# Create .env file if it doesn't exist
if [ ! -f .env ]; then
    echo "Creating .env file from .env.example..."
    cp .env.example .env
    echo "Please edit .env file if needed before starting services."
fi

# Create network if it doesn't exist
if ! docker network inspect ai-network > /dev/null 2>&1; then
    echo "Creating Docker network: ai-network"
    docker network create ai-network
fi

# Start the main stack
echo "Starting services (PostgreSQL, Ollama, ComfyUI, SeaweedFS, OCR, API)..."
docker-compose up -d

# Wait for services to be healthy
echo "Waiting for services to be healthy..."
sleep 30

# Check service status
echo "Checking service status..."
docker-compose ps

echo ""
echo "AI Server Stack Started!"
echo ""
echo "Services:"
echo "  - PostgreSQL:      127.0.0.1:5432"
echo "  - Ollama:          127.0.0.1:11434"
echo "  - ComfyUI:         127.0.0.1:8188"
echo "  - SeaweedFS S3:    127.0.0.1:8333"
echo "  - OCR:             127.0.0.1:8100"
echo "  - FastAPI:         127.0.0.1:8000"
echo "  - Web UI:          http://127.0.0.1:8000"
echo "  - API Docs:        http://127.0.0.1:8000/docs"
echo ""
echo "Pull Ollama models: docker compose -f docker-compose.ollama.yml run --rm ollama-init"
echo ""
echo "Commands:"
echo "  - View logs:       docker-compose logs -f"
echo "  - Stop all:        docker-compose down"
echo "  - Restart:         docker-compose restart"
echo ""
