# Xeno — Local AI Platform

A fully local, self-hosted AI platform for chat, vision, image generation, video generation, document RAG and long-term memory, built to run on a single 8 GB NVIDIA GPU.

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

The API container runs `alembic upgrade head` before starting (`docker/api-entrypoint.sh`), so the database schema is created automatically. The first start also builds the ComfyUI, OCR and API images and downloads the PaddleOCR-VL-1.6 models into the `ocr_models` volume; expect the OCR service to take a while to become healthy.

`start.sh` copies `.env.example` to `.env` if it does not exist. Set `POSTGRES_PASSWORD` there (and any other overrides) before first start.

The `ltxvideo` service is behind the `ltxvideo` Compose profile and is not started by default. Enable it with:

```bash
docker-compose --profile ltxvideo up -d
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
┌───────────────────────────────────────────────────────────────┐
│                     Docker Compose Stack (ai-network)         │
├──────────────┬──────────────┬──────────────┬─────────────────┤
│ PostgreSQL   │ Ollama       │ ComfyUI      │ API (FastAPI)   │
│ :5432        │ :11434       │ :8188        │ :8000           │
│ - pgvector   │ - chat LLMs  │ - SD1.5 /    │ - auth + JWT    │
│ - memories   │ - vision     │   SDXL image │ - chat stream   │
│ - RAG chunks │ - embeddings │ - Wan / LTX  │ - LangGraph     │
│              │              │   video      │ - GPU scheduler │
├──────────────┼──────────────┼──────────────┴─────────────────┤
│ SeaweedFS S3 │ OCR service  │ Optional: LTX-Video (profile)  │
│ :8333        │ :8100        │ no port exposed                │
│ - file store │ - PaddleOCR- │                                │
│   (xeno-files)│   VL-1.6    │                                │
└──────────────┴──────────────┴────────────────────────────────┘
```

All services communicate over the `ai-network` bridge network; host ports are bound to `127.0.0.1`. The API also serves the bundled frontend at `/` (static assets under `/static`).

## Services

| Service | Port | Description |
|---------|------|-------------|
| PostgreSQL | 5432 | `pgvector/pgvector:pg16`; users, conversations, memories, documents, chunks, jobs and GPU lock state |
| Ollama | 11434 | Chat LLMs, vision models and embeddings |
| ComfyUI | 8188 | Image and video generation via workflow JSON in `config/workflows/` |
| LTX-Video | — | Optional (`--profile ltxvideo`) local LTX-Video service |
| SeaweedFS S3 | 8333 | Local S3-compatible object storage (`xeno-files` bucket) for uploads and generated outputs |
| OCR | 8100 | PaddleOCR-VL-1.6 document parsing service (`/health`, `/parse`), built from `docker/ocr/Dockerfile` |
| FastAPI (API) | 8000 | Main API, auth, LangGraph agent, GPU scheduler, frontend and `/docs` |

The API waits for PostgreSQL, Ollama, ComfyUI, SeaweedFS and OCR to be healthy before starting.

## API Endpoints

All `/api/*` routes except `/api/auth/register` and `/api/auth/login` require a bearer JWT.

### Auth
- `POST /api/auth/register` - Create an account, returns a token
- `POST /api/auth/login` - Log in, returns a token
- `GET /api/auth/me` - Current user

### Core
- `GET /health` - Health check
- `GET /api/models` - List registered models
- `GET /api/system/gpu` - GPU status and lock state
- `GET /api/system/status` - Overall system status

### Chat and Conversations
- `GET /api/conversations` - List conversations
- `POST /api/conversations` - Create a conversation
- `GET /api/conversations/{id}` - Get a conversation with messages
- `PATCH /api/conversations/{id}` - Rename/update a conversation
- `DELETE /api/conversations/{id}` - Delete a conversation
- `POST /api/chat/stream` - Streaming chat (SSE); pass `image_key` for vision models and `use_documents` for document RAG

### Agent
- `POST /api/agent/run` - Run the LangGraph agent with tools (image, video, memory, documents)
- `POST /api/agent/runs/{run_id}/approve` - Approve or reject a pending tool action
- `GET /api/agent/runs` - List agent runs
- `GET /api/agent/runs/{run_id}` - Get a run with its trace

### Generation and Jobs
- `POST /api/images/generate` - Queue a text-to-image or image-to-image job (202)
- `POST /api/videos/generate` - Queue a text-to-video or image-to-video job (202, requires ComfyUI)
- `GET /api/jobs` - List generation jobs
- `GET /api/jobs/{job_id}` - Get job status
- `POST /api/jobs/{job_id}/cancel` - Cancel a queued/running job
- `GET /api/jobs/{job_id}/output` - Download the generated image or video

### Documents, Memories and Files
- `POST /api/documents` - Upload a document, store it in SeaweedFS, OCR it and index chunks
- `GET /api/documents` / `GET /api/documents/{id}` - List or inspect documents
- `POST /api/documents/{id}/reingest` - Re-run OCR and indexing (202)
- `DELETE /api/documents/{id}` - Delete a document and its chunks
- `POST /api/documents/search` - Vector search over document chunks
- `GET /api/memories` / `POST /api/memories` / `DELETE /api/memories/{id}` - Long-term memories and preferences
- `POST /api/memories/search` - Semantic memory search
- `POST /api/files/upload` - Upload a file to SeaweedFS
- `GET /api/files/{key}` - Download a stored file

## Model Registry

Models are configured in `config/models.yaml` (all <= 13B, quantised or offloaded for 8 GB VRAM):

- **Chat** (Ollama): `qwen3:8b` (default), `qwen3:4b`, `llama3.1:8b`, `gemma3:4b`, `qwen2.5-coder:7b`
- **Vision** (Ollama): `qwen2.5vl:7b` (default), `qwen2.5vl:3b`, `gemma3:4b-vision`
- **Embeddings** (Ollama, 1024-dim): `qwen3-embedding:0.6b` (default), `bge-m3`
- **Image** (ComfyUI): `sd15` (default, t2i + i2i), `epicrealism`, `sdxl-turbo`
- **Video** (ComfyUI): `wan22-ti2v-5b` (default, t2v + i2v), `wan21-t2v-1.3b`, `ltx-video-2b` (t2v + i2v)

ComfyUI workflow JSON files live in `config/workflows/`, and expected model file names in `config/comfyui_models.yaml`.

## Database Schema

- `users` - Accounts and password hashes
- `conversations` - Conversation metadata per user
- `messages` - Chat messages and metadata
- `memories` - Long-term user memories/preferences with embeddings
- `documents` - Uploaded documents (stored in SeaweedFS) and ingest status
- `document_chunks` - Chunked document text with 1024-dim embeddings for RAG
- `generation_jobs` - Image/video job tracking, status and output keys
- `gpu_lock` - Single-holder GPU lock with lease/expiry
- `execution_logs` - Model/task performance logging
- `agent_runs` - Agent run state, approvals and traces

## Resource Management

GPU memory: 8 GB VRAM (RTX 3070)
System RAM: ~14 GiB available

A database-backed GPU lock (`gpu_lock`) ensures only one GPU-heavy task runs at a time. Long tasks such as video generation hold the lock for their duration, so new chat or generation requests wait or are rejected until it is released. Models are loaded sequentially to avoid OOM errors.

## Project Structure

```
xeno-bot/
├── app/
│   ├── agents/          # LangGraph agent graph and tools
│   ├── api/             # FastAPI routes (auth, chat, agent, generation, documents, memories, files, system)
│   ├── core/            # Configuration, security and runtime wiring
│   ├── db/              # Database models and connection
│   ├── models/          # Model registry loader
│   ├── prompts/         # System and task prompts
│   └── services/        # LLM, ComfyUI, storage, OCR, ingest, retrieval, memory, GPU scheduler
├── config/
│   ├── models.yaml      # Model registry
│   ├── comfyui_models.yaml
│   └── workflows/       # ComfyUI workflow JSON
├── docker/
│   ├── api-entrypoint.sh
│   ├── comfyui/
│   └── ocr/             # PaddleOCR-VL service image
├── frontend/            # Bundled web UI (vanilla JS)
├── services/ocr/        # PaddleOCR-VL FastAPI service
├── migrations/          # Alembic migrations
├── tests/               # Pytest suite
├── ComfyUI/             # Vendored ComfyUI (built into image)
├── LTX-Video/           # Vendored LTX-Video (optional image)
├── docker-compose.yml   # Docker orchestration
├── Dockerfile           # API container
├── start.sh             # Start script
└── stop.sh              # Stop script
```

## Development

### Running Tests

```bash
.venv/bin/python -m pytest -q
```

### Adding a New Model

1. Add it to `config/models.yaml`
2. Add or reuse a ComfyUI workflow in `config/workflows/` (image/video), or pull the model in Ollama (chat/vision/embeddings)
3. Add API support only if it needs a new capability

### Adding a New Agent Tool

1. Implement the tool in `app/agents/tools.py`
2. Register it in `app/agents/graph.py` and update prompts in `app/prompts/`
3. Add API endpoint if needed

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
