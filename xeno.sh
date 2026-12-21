#!/usr/bin/env bash
# Xeno stack control.
#
#   ./xeno.sh init                 create .env (random secrets) + data dirs, adopt legacy data
#   ./xeno.sh up [--dev]           build and start the stack (--dev: live-reload API)
#   ./xeno.sh down                 stop the stack (data is kept)
#   ./xeno.sh restart [service]    restart everything or one service
#   ./xeno.sh status               containers, health and GPU
#   ./xeno.sh logs [service]       follow logs
#   ./xeno.sh models ollama|comfyui|all [--only a,b]
#                                  pull Ollama models / download ComfyUI weights
#   ./xeno.sh backup               pg_dump to $XENO_DATA_DIR/backups (keeps the newest 14)
#   ./xeno.sh reset-db             back up, then recreate the app schema (asks first)
#   ./xeno.sh update               git pull, rebuild, restart
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

COMPOSE=(docker compose -f docker-compose.yml)
DATA_SUBDIRS=(postgres ollama/models comfyui/models comfyui/input comfyui/output comfyui/temp comfyui/user seaweedfs ocr/paddlex ocr/hf)

log() { printf '\033[1;36m[xeno]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[xeno]\033[0m %s\n' "$*" >&2; exit 1; }

rand() { openssl rand -hex "${1:-32}" 2>/dev/null || head -c "${1:-32}" /dev/urandom | od -An -tx1 | tr -d ' \n'; }

env_get() { [ -f .env ] && grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }

env_set() {  # env_set KEY VALUE  (replace or append, never prints the value)
    if grep -qE "^$1=" .env; then
        local tmp; tmp="$(mktemp)"
        awk -v k="$1" -v v="$2" 'BEGIN{FS=OFS="="} $1==k {print k "=" v; next} {print}' .env > "$tmp"
        cat "$tmp" > .env && rm -f "$tmp"
    else
        printf '%s=%s\n' "$1" "$2" >> .env
    fi
}

data_dir() {
    local d; d="$(env_get XENO_DATA_DIR)"
    [ -n "$d" ] || die "XENO_DATA_DIR is not set; run ./xeno.sh init"
    printf '%s' "$d"
}

require_docker() {
    docker info >/dev/null 2>&1 || die "Docker is not running (start Docker Desktop)."
    docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is required (docker compose ...)."
}

cmd_init() {
    if [ ! -f .env ]; then
        cp .env.example .env
        chmod 600 .env
        log "Created .env from .env.example"
    fi
    # Fill only what is missing or a known placeholder, so an existing Postgres
    # cluster keeps working with the password it was initialised with.
    [ -n "$(env_get XENO_DATA_DIR)" ] && [ "$(env_get XENO_DATA_DIR)" != "/home/you/ai-data" ] \
        || env_set XENO_DATA_DIR "$HOME/ai-data"
    [ -n "$(env_get POSTGRES_PASSWORD)" ] || env_set POSTGRES_PASSWORD "$(rand 24)"
    case "$(env_get JWT_SECRET)" in ""|change-me-in-env) env_set JWT_SECRET "$(rand 32)"; log "Generated JWT_SECRET";; esac
    [ -n "$(env_get S3_ACCESS_KEY)" ] || env_set S3_ACCESS_KEY "xeno-$(rand 6)"
    [ -n "$(env_get S3_SECRET_KEY)" ] || env_set S3_SECRET_KEY "$(rand 24)"
    # Keys added to .env.example later are appended with their defaults.
    while IFS='=' read -r key value; do
        [[ "$key" =~ ^[A-Z_][A-Z0-9_]*$ ]] || continue
        grep -qE "^${key}=" .env || printf '%s=%s\n' "$key" "$value" >> .env
    done < .env.example

    local data; data="$(data_dir)"
    for sub in "${DATA_SUBDIRS[@]}"; do mkdir -p "$data/$sub" 2>/dev/null || true; done
    log "Data root: $data"
    adopt_legacy_comfy_models "$data"
}

# Older checkouts kept ComfyUI weights in ./ComfyUI/models. Move them into the
# data root (same filesystem = instant), resolving symlinks such as ones that
# point into ~/.cache/huggingface, which containers cannot follow.
adopt_legacy_comfy_models() {
    local data="$1" src="$ROOT/ComfyUI/models" moved=0
    [ -d "$src" ] || return 0
    while IFS= read -r -d '' f; do
        local rel="${f#"$src"/}" dest="$data/comfyui/models/${f#"$src"/}"
        [ -e "$dest" ] && continue
        mkdir -p "$(dirname "$dest")"
        if [ -L "$f" ]; then
            local real; real="$(readlink -f "$f")"
            [ -f "$real" ] || continue
            ln "$real" "$dest" 2>/dev/null || cp "$real" "$dest"
            rm -f "$f"
        else
            mv "$f" "$dest"
        fi
        log "Adopted ComfyUI model: $rel"
        moved=$((moved + 1))
    done < <(find "$src" \( -type f -o -type l \) \( -name '*.safetensors' -o -name '*.ckpt' -o -name '*.pt' -o -name '*.pth' -o -name '*.gguf' \) -print0)
    [ "$moved" -eq 0 ] || log "Moved $moved model file(s) into $data/comfyui/models"
}

cmd_up() {
    require_docker
    [ -f .env ] || cmd_init
    local files=("${COMPOSE[@]}")
    if [ "${1:-}" = "--dev" ]; then files+=(-f docker-compose.dev.yml); fi
    docker info 2>/dev/null | grep -qi nvidia || log "Warning: NVIDIA runtime not detected; GPU services will fail."
    "${files[@]}" up -d --build --remove-orphans
    log "Waiting for the API to become healthy..."
    for _ in $(seq 1 60); do
        if [ "$(docker inspect -f '{{.State.Health.Status}}' xeno-api 2>/dev/null)" = "healthy" ]; then
            log "Xeno is up: http://$(env_get XENO_BIND | sed 's/0.0.0.0/localhost/'):$(env_get XENO_PORT)"
            return 0
        fi
        sleep 5
    done
    "${COMPOSE[@]}" ps
    die "API not healthy after 5 minutes; check ./xeno.sh logs api"
}

cmd_status() {
    require_docker
    "${COMPOSE[@]}" ps --format 'table {{.Name}}\t{{.Status}}\t{{.Ports}}'
    echo
    nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu --format=csv 2>/dev/null || true
    echo
    du -sh "$(data_dir)"/* 2>/dev/null || true
}

cmd_models() {
    require_docker
    local which="${1:-all}"; shift || true
    case "$which" in
        ollama)
            "${COMPOSE[@]}" up -d ollama
            "${COMPOSE[@]}" run --rm ollama-models "$@" ;;
        comfyui)
            "${COMPOSE[@]}" run --rm comfyui-models "$@" ;;
        all)
            cmd_models ollama "$@"
            cmd_models comfyui "$@" ;;
        *) die "usage: ./xeno.sh models ollama|comfyui|all [--only a,b]" ;;
    esac
}

cmd_backup() {
    require_docker
    local dir; dir="$(data_dir)/backups"
    mkdir -p "$dir"
    local file; file="$dir/ai_server-$(date +%Y%m%d-%H%M%S).dump"
    docker exec xeno-postgres pg_dump -U ai_admin -d ai_server -Fc > "$file"
    log "Backup written: $file ($(du -h "$file" | cut -f1))"
    ls -1t "$dir"/ai_server-*.dump 2>/dev/null | tail -n +15 | xargs -r rm -f
}

cmd_reset_db() {
    require_docker
    printf 'This deletes every user, chat, memory and document record (files in SeaweedFS stay).\nType "reset" to continue: '
    local answer; read -r answer
    [ "$answer" = "reset" ] || die "Aborted."
    cmd_backup
    docker exec xeno-postgres psql -U ai_admin -d ai_server -v ON_ERROR_STOP=1 \
        -c 'DROP SCHEMA IF EXISTS app CASCADE' -c 'DROP TABLE IF EXISTS public.alembic_version'
    "${COMPOSE[@]}" restart api
    log "Schema dropped; the API re-ran migrations on restart."
}

main() {
    local cmd="${1:-help}"; shift || true
    case "$cmd" in
        init) cmd_init ;;
        up|start) cmd_up "$@" ;;
        down|stop) require_docker; "${COMPOSE[@]}" down ;;
        restart) require_docker; "${COMPOSE[@]}" restart "$@" ;;
        status|ps) cmd_status ;;
        logs) require_docker; "${COMPOSE[@]}" logs -f --tail 200 "$@" ;;
        models) cmd_models "$@" ;;
        backup) cmd_backup ;;
        reset-db) cmd_reset_db ;;
        update) cmd_backup && git pull --ff-only && cmd_up ;;
        *) awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0" ;;
    esac
}

main "$@"
