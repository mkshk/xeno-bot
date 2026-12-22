# Xeno — Local AI Platform

A fully local, self-hosted AI platform for chat, vision, image generation, video generation, document RAG and long-term memory, built to run on a single 8 GB NVIDIA GPU.

## Quick Start

Requirements: Docker Desktop (WSL 2 backend, with WSL integration enabled for this distro) or Docker Engine with the NVIDIA Container Toolkit, plus an NVIDIA driver that supports CUDA 13 (the ComfyUI image is built on `pytorch:2.11.0-cuda13.0`).

```bash
./xeno.sh init          # .env with random secrets, data dirs under ~/ai-data
./xeno.sh up            # build + start; waits until the API is healthy
./xeno.sh models all    # pull Ollama models + download ComfyUI weights (~60 GB)
```

Open http://127.0.0.1:8000 and create your account. Other commands:

| Command | What it does |
|---|---|
| `./xeno.sh status` | containers + health, GPU usage, data-dir sizes |
| `./xeno.sh logs [service]` | follow logs |
| `./xeno.sh models ollama --only qwen3:8b,bge-m3` | pull only some Ollama models |
| `./xeno.sh models comfyui --only wan2.2` | download only matching ComfyUI files |
| `./xeno.sh backup` | `pg_dump` to `$XENO_DATA_DIR/backups` (keeps 14) |
| `./xeno.sh reset-db` | back up, then recreate the app schema (asks first) |
| `./xeno.sh update` | back up, `git pull`, rebuild, restart |
| `./xeno.sh up --dev` | API with live reload from the working tree (`docker-compose.dev.yml`) |
| `./xeno.sh down` | stop everything; data is kept |

`start.sh` / `stop.sh` still work and call `xeno.sh up` / `xeno.sh down`.

The API container runs `alembic upgrade head` before starting and then refuses to start if the database has tables that do not match the models (left over from an older version), with instructions instead of failing on the first request. In `APP_ENV=production` it also refuses to start with a placeholder or short `JWT_SECRET`.

### Where data lives

Everything stateful is a bind mount under one directory, `XENO_DATA_DIR` in `.env` (default `~/ai-data`). There are no named Docker volumes, so rebuilding images, renaming the project or `docker compose down` never loses data, and the directory can be backed up or moved as a whole.

```
~/ai-data/
├── postgres/            PostgreSQL 16 + pgvector cluster
├── ollama/              Ollama keys + models (models/blobs, models/manifests)
├── comfyui/models/      checkpoints/, diffusion_models/, text_encoders/, vae/ ...
├── comfyui/{input,output,temp,user}
├── seaweedfs/           object store: uploads and generated media (bucket xeno-files)
├── ocr/{paddlex,hf}     PaddleOCR-VL-1.6 weights (downloaded on first parse)
└── backups/             ./xeno.sh backup dumps
```

`./xeno.sh init` also adopts weights from an old `./ComfyUI/models` checkout: it moves them into `comfyui/models/` and resolves symlinks into `~/.cache/huggingface` (containers cannot follow those) by hard-linking the real file.

### Models

`config/models.yaml` is the single source of truth. `./xeno.sh models ollama` pulls every Ollama tag it references through the running Ollama server (`python -m app.setup_models ollama`), and `./xeno.sh models comfyui` downloads the files in `config/comfyui_models.yaml` into `comfyui/models/`, skipping files that already exist and resuming partial downloads. `python -m app.setup_models check` (also a test) fails if a ComfyUI model in the registry has no download entry.

### Local development without Docker

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
APP_ENV=development uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

## Hosting on an always-on laptop

The stack is built to come back by itself: every service has `restart: unless-stopped`, a healthcheck that uses a binary present in its image, and rotated logs (3 × 10 MB). What is left is making sure the machine and Docker stay up:

1. **Docker Desktop**: Settings → General → *Start Docker Desktop when you sign in*; Settings → Resources → WSL integration → enable this distro (the bind mounts point into it). Enable Windows auto sign-in, or start Docker Desktop from Task Scheduler at boot, so containers return after a reboot without a login.
2. **Power**: Windows power settings → when plugged in, *never* sleep, and lid close → *Do nothing*.
3. **Memory**: Docker Desktop's VM gets WSL's memory limit (half of host RAM by default; this machine currently sees ~14.6 GiB). Wan 2.2 5B offloads weights to system RAM, so raise it in `%UserProfile%\.wslconfig` if the laptop has room, e.g. `[wsl2]` / `memory=24GB`, then `wsl --shutdown`.
4. **Reaching it from other devices**: set `XENO_BIND=0.0.0.0` in `.env` and run `./xeno.sh up`; Docker Desktop publishes port 8000 on the Windows host, so allow inbound TCP 8000 for *Private* networks in Windows Firewall. Only the API is published this way. Postgres, Ollama, ComfyUI, S3 and OCR stay on `127.0.0.1`. For access from outside your LAN use a tunnel (Tailscale, Cloudflare Tunnel) rather than router port-forwarding.
5. **Sign-ups**: after creating your accounts set `ALLOW_REGISTRATION=false`; only the very first account can then be created on an empty database.
6. **Backups**: WSL has systemd enabled, so a cron entry works: `0 3 * * * /home/xeno/ai-server/xeno.sh backup`. Copy `~/ai-data/backups` (and ideally `~/ai-data/seaweedfs`) off the laptop periodically.

## Architecture

```
┌───────────────────────────────────────────────────────────────┐
│                 Docker Compose project "xeno" (xeno-net)      │
├──────────────┬──────────────┬──────────────┬─────────────────┤
│ PostgreSQL   │ Ollama       │ ComfyUI      │ API (FastAPI)   │
│ :5432        │ :11434       │ :8188        │ :8000           │
│ - pgvector   │ - chat LLMs  │ - SD1.5 /    │ - auth + JWT    │
│ - memories   │ - vision     │   SDXL image │ - chat stream   │
│ - RAG chunks │ - embeddings │ - Wan / LTX  │ - LangGraph     │
│              │              │   video      │ - GPU scheduler │
├──────────────┼──────────────┼──────────────┴─────────────────┤
│ SeaweedFS S3 │ OCR service  │ All state: bind mounts under   │
│ :8333        │ :8100        │ $XENO_DATA_DIR (see above)     │
│ - file store │ - PaddleOCR- │                                │
│  (xeno-files)│   VL-1.6     │                                │
└──────────────┴──────────────┴────────────────────────────────┘
```

All services talk over the `xeno-net` bridge network. The API also serves the bundled frontend at `/` (static assets under `/static`).

## Services

| Service | Port | Description |
|---------|------|-------------|
| PostgreSQL | 5432 | `pgvector/pgvector:pg16`; users, conversations, memories, documents, chunks, jobs and GPU lock state |
| Ollama | 11434 | Chat LLMs, vision models and embeddings; built from `docker/ollama/` (fast-load wrapper). The chat model and the embedding model stay resident together (`OLLAMA_MAX_LOADED_MODELS=2`, `OLLAMA_KEEP_ALIVE=-1`) |
| ComfyUI | 8188 | Headless image/video engine (no GUI) driven by workflow JSON in `config/workflows/`; upstream ComfyUI `v0.49.0` on torch 2.11 / CUDA 13. Extra flags via `COMFYUI_EXTRA_ARGS` (e.g. `--lowvram`) |
| SeaweedFS S3 | 8333 | Local S3-compatible object storage (`xeno-files` bucket); credentials come from `.env` |
| OCR | 8100 | PaddleOCR-VL-1.6 document parsing (`/health`, `/parse`) on CPU, so it never competes for VRAM |
| FastAPI (API) | 8000 | Main API, auth, LangGraph agent, GPU scheduler, frontend and `/docs`; image is ~0.5 GB (no torch) |

The API waits for PostgreSQL, SeaweedFS and Ollama to be healthy. ComfyUI and OCR only need to have started: they load lazily and the API reports them in `/api/system/status` while they warm up. Host ports other than the API's are bound to `127.0.0.1` and can be moved with `POSTGRES_PORT`, `OLLAMA_PORT`, `COMFYUI_PORT`, `S3_PORT` and `OCR_PORT` if something else on the laptop uses them.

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

- **Chat** (Ollama): `qwen3.5:9b` (default, Q4_K_M), `qwen3.5:4b` (Q8_0), `qwen3:8b` (Q4_K_M), `deepseek-r1:8b` (Q4_K_M, always reasons), `gemma4:e4b` (Q4_K_M), `ministral-3:8b` (Q4_K_M, documents), `qwen2.5-coder:7b` (Q4_K_M, code), plus `qwen3:4b`, `llama3.1:8b`, `gemma3:4b`
- **Vision** (Ollama): `qwen3.5:9b-vision` (default: the default chat model's tag, so images need no model switch), `qwen3-vl:8b` (Q4_K_M), `ministral-3:8b-vision`, `gemma4:e4b-vision`, `qwen2.5vl:7b`, `qwen2.5vl:3b`, `gemma3:4b-vision`

Each entry's `model` is an explicit quantisation tag (e.g. `qwen3.5:9b-q4_K_M`), so a pull never silently changes precision. `thinking` marks reasoning models: `optional` (hybrid; the chat UI shows a **Think** toggle, off by default, and agent/JSON calls never think), `always` (e.g. DeepSeek-R1) or `none`. Reasoning is streamed as `thinking` SSE events, shown as a collapsible "Thought process" and stored in the message's `meta.thinking`.
- **Embeddings** (Ollama, 1024-dim): `qwen3-embedding:0.6b` (default), `bge-m3`
- **Image** (ComfyUI): `sd15` (default, t2i + i2i), `epicrealism`, `sdxl-turbo`
- **Video** (ComfyUI): `wan22-ti2v-5b` (default, t2v + i2v), `wan21-t2v-1.3b`, `ltx-video-2b` (t2v + i2v)

ComfyUI workflow JSON files live in `config/workflows/`, and expected model file names in `config/comfyui_models.yaml`. LTX-Video runs as a ComfyUI checkpoint in the video workflows (`ltx_t2v`, `ltx_i2v`); it is not a separate service.

## Database Schema

All tables live in the `app` schema of the `ai_server` database and are created by the Alembic migration in `migrations/versions/` (`alembic upgrade head`, revision `3f6b2c9d41a7`).

- `app.users` - Accounts and password hashes
- `app.conversations` - Conversation metadata per user
- `app.messages` - Chat messages and metadata
- `app.memories` - Long-term user memories/preferences with embeddings
- `app.documents` - Uploaded documents (stored in SeaweedFS) and ingest status
- `app.document_chunks` - Chunked document text with 1024-dim embeddings for RAG
- `app.generation_jobs` - Image/video job tracking, status and output keys
- `app.gpu_lock` - Single-holder GPU lock with lease/expiry
- `app.execution_logs` - Model/task performance logging
- `app.agent_runs` - Agent run state, approvals and traces

## Resource Management

GPU memory: 8 GB VRAM (RTX 3070)
System RAM: ~14 GiB visible to Docker by default (see *Hosting* → Memory)

A database-backed GPU lock (`gpu_lock`) ensures only one GPU-heavy task runs at a time. Long tasks such as video generation hold the lock for their duration, so new chat or generation requests wait or are rejected until it is released. Models are loaded sequentially to avoid OOM errors.

### GPU warm start

Inference on the 3070 runs at the expected speed (~45-60 tok/s for 7-9B Q4 models); what made replies feel slow was *loading* models. Measured on this WSL2 laptop, and fixed:

| Cause | Before | Fix |
|---|---|---|
| llama.cpp's default mmap load under WSL2 copies pageable memory to the GPU at ~0.3 GB/s | 60-130 s per 5-6 GB model | `docker/ollama/llama-server-wrapper.sh` forces `--load-mode dio` (direct I/O into pinned buffers): 4-10 s. `OLLAMA_LOAD_MODE=passthrough` turns it off |
| CUDA kernels JIT-compiled into a cache inside the container, lost on every recreate | first load/tokens stalled ~1 min after each restart | `CUDA_CACHE_PATH` on the data mount, 4 GiB |
| Every chat message embeds its query for memory search; with one model slot that evicted the chat model | two model loads per message | `OLLAMA_MAX_LOADED_MODELS=2` (chat + 1 GB embedding model fit together) |
| Idle models unloaded after 10 min | cold first message | `OLLAMA_KEEP_ALIVE=-1`; Ollama still evicts when another model needs the VRAM |

The API also preloads models (`app/services/warmup.py`, disable with `OLLAMA_WARMUP=false`): the default chat + embedding models at startup, the model picked in the UI before you send (`POST /api/models/warm`), and whatever was loaded before a ComfyUI job once that job releases the GPU. Preloads never take the GPU lock and skip while a GPU task holds it; generation jobs wait for an in-flight preload before freeing VRAM. Result: first token ~0.7 s on a warm model, ~5-13 s when switching to another chat model.

### Prompt caching and token accounting

llama.cpp reuses the KV cache for the longest **exact prefix** a prompt shares with an earlier one (the same rule as hosted prompt caching): a cached token costs ~0.05 ms instead of ~0.7 ms to process. Xeno builds prompts to maximise that:

- **Layout, most to least stable** (`app/services/chat_context.py`): a static system prompt, then the history, then the new user turn carrying this turn's memory hits and document excerpts. (They used to sit in the system prompt, so the first tokens changed on every message and nothing was reused.)
- **History by token budget, not message count**: it fills the model's context window minus reserves for the reply and the new turn, and drops the oldest messages `CHAT_HISTORY_STEP` (8) at a time, so the prefix stays identical between drops.
- **Fixed context per model**: `context` in `config/models.yaml` is sent as `num_ctx` with every request for that tag (a different value reloads the model); the values were measured to keep each model 100% on the GPU beside the embedding model.
- **Cache tiers**: the live conversation's KV in VRAM; recent prompts in RAM (`OLLAMA_PROMPT_CACHE_RAM_MIB`, default 2048, LRU), so returning to another conversation or repeating a long document is also a hit.
- **Keeping it warm (TTL)**: the cache dies with the model. After startup, after a ComfyUI job, and when you open a conversation or pick a model, the API replays the conversation's prefix with `num_predict=1` (`POST /api/chat/prime`). Automatic re-priming covers conversations active within `PROMPT_CACHE_TTL_S` (default 1800 s), up to 2, on one model.

Every reply records Claude-API-style usage in `meta.usage` (shown under each reply in the UI; hover for details): `prompt_tokens` = `input_tokens` (processed) + `cache_read_tokens`, `output_tokens`, time to first token, prompt/generation speed and model load time. `GET /api/usage?days=30` totals them per model with the cache hit rate.

Measured (Qwen3.5 9B, ~1.5k-token conversation): follow-up turns 90-98% cached with first token in 0.2-0.3 s; after switching to another model and back, the re-primed conversation was 98% cached (first token 0.19 s) instead of a full re-read.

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
│   ├── setup_models.py  # Model provisioning CLI (Ollama pulls, manifest check)
│   └── services/        # LLM, ComfyUI, storage, OCR, ingest, retrieval, memory, GPU scheduler
├── config/
│   ├── models.yaml      # Model registry
│   ├── comfyui_models.yaml
│   └── workflows/       # ComfyUI workflow JSON
├── docker/
│   ├── api-entrypoint.sh
│   ├── comfyui/         # Headless ComfyUI image + model downloader
│   ├── ocr/             # PaddleOCR-VL service image
│   └── seaweedfs/       # SeaweedFS entrypoint (renders S3 credentials from env)
├── frontend/            # Bundled web UI (vanilla JS)
├── services/ocr/        # PaddleOCR-VL FastAPI service
├── migrations/          # Alembic migrations
├── tests/               # Pytest suite
├── docker-compose.yml   # The whole stack (+ `setup` profile: model provisioning)
├── docker-compose.dev.yml  # Live-reload override for the API
├── Dockerfile           # API container
├── xeno.sh              # init / up / down / status / logs / models / backup / update
├── start.sh, stop.sh    # Wrappers around xeno.sh
```

## Development

### Running Tests

```bash
.venv/bin/python -m pytest -q
```

The suite runs on SQLite and needs no services. `tests/test_stack.py` statically checks the compose stack (healthchecks, bind mounts, secrets, Dockerfiles, requirements vs. imports, registry vs. download manifest) and runs `docker compose config` when Docker is installed. `tests/test_postgres.py` exercises the raw pgvector SQL against a real database and is skipped unless you point it at one:

```bash
docker exec xeno-postgres createdb -U ai_admin xeno_test
XENO_TEST_DATABASE_URL="postgresql+asyncpg://ai_admin:$(grep ^POSTGRES_PASSWORD= .env | cut -d= -f2-)@127.0.0.1:5432/xeno_test" \
  .venv/bin/python -m pytest -q tests/test_postgres.py
```

### Adding a New Model

1. Add it to `config/models.yaml`
2. Add or reuse a ComfyUI workflow in `config/workflows/` (image/video), or pull the model in Ollama (chat/vision/embeddings)
3. Add API support only if it needs a new capability

### Adding a New Agent Tool

1. Implement the tool in `app/agents/tools.py`
2. Register it in `app/agents/graph.py` and update prompts in `app/prompts/`
3. Add API endpoint if needed

## Hardware Requirements

- GPU: NVIDIA GeForce RTX 3070 (8 GB VRAM)
- RAM: 16 GB recommended
- Storage: ~80 GB for all registered models (Ollama ~35 GB, ComfyUI ~45 GB) plus your files
- NVIDIA driver with CUDA 13 support

## License

MIT
