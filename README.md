# Local AI Platform

A fully local, self-hosted, modular AI platform with multiple specialized AI agents for chat, vision, image generation, video generation, embeddings, and reasoning.

## Quick Start

### Docker Compose (Production)

```bash
# Start all services
./start.sh

# Stop all services
./stop.sh

# View logs
docker-compose logs -f
```

### Local Development (WSL)

```bash
# Activate virtual environment
source .venv/bin/activate

# Start FastAPI
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

## Architecture

```
┌─────────────────────────────────────────────────┐
│              Docker Compose Stack               │
├─────────────────────────────────────────────────┤
│  PostgreSQL (5432)  │  Ollama (11434)  │ API (8000) │
│  - pgvector         │  - qwen3:4b      │  - FastAPI   │
│  - embeddings       │  - gemma3:4b     │  - LangGraph │
│                     │  - nomic-embed   │             │
└─────────────────────────────────────────────────┘
                    │
            ┌───────┴───────┐
            │   Host OS     │
            │   WSL2/WSL    │
            │               │
            │  ┌─────────┐  │
            │  │ComfyUI  │  │ (External)
            │  │ :8188   │  │
            │  └─────────┘  │
            └───────────────┘
```

## Services

| Service | Port | Description |
|---------|------|-------------|
| PostgreSQL | 5432 | Database with pgvector for embeddings |
| Ollama | 11434 | LLM (Qwen 3), Vision (Gemma 3), Embeddings (Nomic) |
| FastAPI | 8000 | Main API with LangGraph agents |
| ComfyUI | 8188 | Video generation (external, manual start) |

## API Endpoints

### Core
- `GET /health` - Health check
- `GET /api/models` - List all registered models
- `GET /api/system/resources` - GPU and system memory info

### Models
- `POST /api/chat` - Chat with Qwen 3
- `POST /api/vision/analyze` - Image analysis with Gemma 3
- `POST /api/embeddings` - Generate text embeddings (768-dim)
- `POST /api/images/generate` - Generate images with SD1.5
- `POST /api/videos/generate` - Generate videos with Wan 2.1 (requires ComfyUI)

### Agents
- `POST /api/agent/chat` - LangGraph supervisor agent

## Model Registry

Models are configured in `config/models.yaml`:

```yaml
models:
  qwen3-4b:
    id: qwen3:4b
    capability: chat
    backend: ollama
    vram_requirement_mb: 4000
    ram_requirement_mb: 8000
```

## Database Schema

- `app.conversations` - Conversation tracking
- `app.messages` - Chat messages
- `app.embeddings` - Text embeddings (768-dim vectors)
- `app.generation_jobs` - Async job tracking
- `app.model_execution_logs` - Performance logging
- `app.documents` - Document storage with embeddings

## Resource Management

GPU memory: 8 GB VRAM (RTX 3070)
System RAM: ~14 GiB available

Models are loaded sequentially to avoid OOM errors.

## Project Structure

```
ai-server/
├── app/
│   ├── agents/          # LangGraph agents
│   ├── api/             # FastAPI routes
│   ├── backends/        # Model backends (Ollama, Diffusers, ComfyUI)
│   ├── core/            # Configuration
│   ├── db/              # Database models and connection
│   ├── models/          # Model registry
│   ├── resources/       # GPU/memory monitoring
│   └── services/        # Model gateway
├── config/              # Model registry YAML
├── generated/           # Output files
├── migrations/          # Alembic migrations
├── ComfyUI/             # Video generation (external)
├── docker-compose.yml   # Docker orchestration
├── Dockerfile           # API container
├── start.sh             # Start script
└── stop.sh              # Stop script
```

## Development

### Adding a New Model

1. Add to `config/models.yaml`
2. Create backend if needed
3. Register in `app/services/model_gateway.py`
4. Add API endpoint if needed

### Adding a New Agent

1. Create agent in `app/agents/`
2. Define tools
3. Register in supervisor
4. Add API endpoint

## Documentation

- [PROJECT_AUDIT.md](PROJECT_AUDIT.md) - Initial project audit
- [IMPLEMENTATION_SUMMARY.md](IMPLEMENTATION_SUMMARY.md) - Implementation details
- [DOCKER_SETUP.md](DOCKER_SETUP.md) - Docker Compose setup guide

## Hardware Requirements

- GPU: NVIDIA GeForce RTX 3070 (8 GB VRAM)
- RAM: 16 GB recommended
- Storage: 50 GB+ for models

## License

MIT
