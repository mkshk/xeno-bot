# Docker Compose Setup

This production-ready Docker Compose setup orchestrates all AI platform services.

## Prerequisites

1. **Docker** and **Docker Compose** installed
2. **NVIDIA Docker runtime** for GPU support
3. **NVIDIA drivers** installed on host

### Installing NVIDIA Docker Runtime

```bash
# Add NVIDIA repositories
distribution=$(. /etc/os-release;echo $ID$VERSION_ID)
curl -s -L https://nvidia.github.io/nvidia-docker/gpgkey | sudo apt-key add -
curl -s -L https://nvidia.github.io/nvidia-docker/$distribution/nvidia-docker.list | sudo tee /etc/apt/sources.list.d/nvidia-docker.list

# Install nvidia-docker2
sudo apt-get update
sudo apt-get install -y nvidia-docker2
sudo systemctl restart docker

# Test GPU access
docker run --rm --gpus all nvidia/cuda:11.0.3-base-ubuntu20.04 nvidia-smi
```

## Quick Start

1. **Configure environment:**
   ```bash
   cp .env.example .env
   # Edit .env if needed
   ```

2. **Start all services:**
   ```bash
   ./start.sh
   ```

3. **Stop all services:**
   ```bash
   ./stop.sh
   ```

## Services

| Service | Port | Description |
|---------|------|-------------|
| PostgreSQL | 5432 | Database with pgvector |
| Ollama | 11434 | LLM and embedding models |
| FastAPI | 8000 | Main API server |

## Access Points

- **API:** http://127.0.0.1:8000
- **API Docs:** http://127.0.0.1:8000/docs
- **PostgreSQL:** 127.0.0.1:5432
- **Ollama:** 127.0.0.1:11434

## Volumes

Data is persisted in Docker volumes:
- `ai-postgres-data` - PostgreSQL data
- `ai-ollama-data` - Ollama models

## ComfyUI

ComfyUI runs **externally** (not in Docker Compose) due to:
- Large memory footprint (~11.6 GiB RAM)
- Complex model directory structure
- External workflow export requirement

### Running ComfyUI

```bash
cd ~/ai-server/ComfyUI
source .venv/bin/activate
python main.py --listen 127.0.0.1 --port 8188
```

## Pulling Ollama Models

First time setup requires pulling models:

```bash
# Option 1: Use the init script
docker-compose -f docker-compose.ollama.yml up
docker-compose -f docker-compose.ollama.yml down

# Option 2: Pull manually
docker exec -it ai-ollama ollama pull qwen3:4b
docker exec -it ai-ollama ollama pull gemma3:4b
docker exec -it ai-ollama ollama pull nomic-embed-text
```

## Docker Compose Commands

```bash
# Start services
docker-compose up -d

# View logs
docker-compose logs -f

# View specific service logs
docker-compose logs -f api
docker-compose logs -f ollama
docker-compose logs -f postgres

# Restart services
docker-compose restart

# Stop services (preserve volumes)
docker-compose down

# Stop services and remove volumes (DELETES DATA)
docker-compose down -v

# Rebuild containers
docker-compose up -d --build

# Scale services (if needed)
docker-compose up -d --scale api=2
```

## Troubleshooting

### GPU Not Detected

If GPU is not available in containers:
```bash
# Check NVIDIA runtime
docker info | grep nvidia

# Check GPU access
docker run --rm --gpus all nvidia/cuda:11.0.3-base-ubuntu20.04 nvidia-smi
```

### Services Not Starting

```bash
# Check service status
docker-compose ps

# Check logs
docker-compose logs

# Restart specific service
docker-compose restart postgres
docker-compose restart ollama
docker-compose restart api
```

### Database Connection Issues

```bash
# Check PostgreSQL is healthy
docker exec ai-postgres pg_isready -U ai_admin

# Access PostgreSQL
docker exec -it ai-postgres psql -U ai_admin -d ai_server
```

### Ollama Not Responding

```bash
# Check Ollama is running
docker exec ai-ollama curl http://localhost:11434/api/tags

# Restart Ollama
docker-compose restart ollama
```

## Production Considerations

### Security

- All services bound to `127.0.0.1` (localhost only)
- Change default passwords in `.env`
- Use secrets management for production credentials
- Enable HTTPS/TLS for API access

### Resource Limits

Edit `docker-compose.yml` to add resource limits:

```yaml
api:
  deploy:
    resources:
      limits:
        cpus: '4'
        memory: 8G
      reservations:
        cpus: '2'
        memory: 4G
```

### Monitoring

Consider adding:
- Prometheus for metrics
- Grafana for visualization
- Log aggregation (ELK stack)
- Health check monitoring

### Backup

Backup PostgreSQL data:
```bash
docker exec ai-postgres pg_dump -U ai_admin ai_server > backup.sql
```

Restore from backup:
```bash
cat backup.sql | docker exec -i ai-postgres psql -U ai_admin ai_server
```

## Adding New Services

To add a new service:

1. Add service to `docker-compose.yml`
2. Add health check
3. Add dependencies if needed
4. Update network configuration
5. Document in this README

Example:
```yaml
new-service:
  image: your-image
  container_name: ai-new-service
  restart: unless-stopped
  networks:
    - ai-network
  depends_on:
    postgres:
      condition: service_healthy
```

## Architecture

```
┌─────────────────────────────────────────────────┐
│                 Docker Network                  │
│                  ai-network                     │
├─────────────────────────────────────────────────┤
│  ┌──────────┐  ┌──────────┐  ┌──────────┐     │
│  │PostgreSQL│  │  Ollama  │  │  FastAPI │     │
│  │  :5432   │  │  :11434  │  │  :8000   │     │
│  └──────────┘  └──────────┘  └──────────┘     │
└─────────────────────────────────────────────────┘
         │              │              │
         └──────────────┴──────────────┘
                        │
                ┌───────┴───────┐
                │   Host OS     │
                │   WSL2/WSL    │
                │               │
                │  ┌─────────┐  │
                │  │ComfyUI  │  │
                │  │ :8188   │  │
                │  └─────────┘  │
                └───────────────┘
```

## Support

For issues:
1. Check service logs: `docker-compose logs`
2. Verify GPU access: `nvidia-smi`
3. Check disk space: `df -h`
4. Review Docker resources: `docker stats`
