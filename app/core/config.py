from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Xeno"
    app_env: str = "production"
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    frontend_dir: Path = Path(__file__).resolve().parents[2] / "frontend"

    database_url: str = "postgresql+asyncpg://ai_admin:ai_password@postgres:5432/ai_server"

    jwt_secret: str = "change-me-in-env"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60 * 24 * 7
    # When false, only the very first account can be created (the owner);
    # everyone after that must be added while registration is open.
    allow_registration: bool = True

    ollama_base_url: str = "http://ollama:11434"
    ollama_timeout_s: float = 300.0
    # -1: keep the last model on the GPU until another needs the VRAM (no idle cold starts).
    ollama_keep_alive: str = "-1"
    # Preload the default chat + embedding models at startup and after ComfyUI jobs.
    ollama_warmup: bool = True
    # Prompt (KV) cache: conversations active within this many seconds are
    # re-primed after their model was reloaded (startup, after a ComfyUI job, a
    # model switch), so the next message reuses the cache instead of re-reading
    # the whole history. At most prompt_cache_prime_max conversations per event.
    prompt_cache_ttl_s: int = 1800
    prompt_cache_prime_max: int = 2
    # Chat prompt budget (tokens): kept free for the reply, and for the new turn
    # (question + memories + document excerpts); history fills the rest of the
    # model's context window, dropping the oldest messages chat_history_step at
    # a time so the cached prefix stays stable between drops.
    chat_reserve_output_tokens: int = 1024
    chat_reserve_turn_tokens: int = 1536
    chat_history_step: int = 8

    s3_endpoint_url: str = "http://seaweedfs-s3:8333"
    s3_access_key: str = "xeno"
    s3_secret_key: str = "xeno-secret-key"
    s3_bucket: str = "xeno-files"
    s3_region: str = "us-east-1"

    comfyui_base_url: str = "http://comfyui:8188"
    comfyui_timeout_s: float = 1800.0
    # Video on an 8 GB card with weight offloading can take well over 30 minutes.
    comfyui_video_timeout_s: float = 3 * 3600.0
    comfyui_poll_interval_s: float = 1.0
    comfyui_client_id: str = "xeno-api"

    ocr_service_url: str = "http://ocr:8100"
    ocr_timeout_s: float = 900.0

    embedding_dim: int = 1024
    rag_chunk_chars: int = 1800
    rag_chunk_overlap: int = 250
    rag_top_k: int = 5
    rag_min_score: float = 0.25
    memory_top_k: int = 5
    memory_min_score: float = 0.2
    max_context_chars: int = 6000

    gpu_lock_ttl_s: int = 60
    gpu_heartbeat_s: int = 15
    gpu_total_vram_mb: int = 8192
    ingest_lock_wait_s: float = 600.0

    agent_max_steps: int = 6
    agent_max_tokens: int = 6000
    agent_max_outputs_per_run: int = 3

    max_upload_mb: int = 50
    chat_rate_limit_per_minute: int = 30
    max_input_chars: int = 12000

    models_config_path: Path = Path(__file__).resolve().parents[2] / "config" / "models.yaml"
    prompt_dir: Path = Path(__file__).resolve().parents[1] / "prompts"
    workflow_dir: Path = Path(__file__).resolve().parents[2] / "config" / "workflows"

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")


WEAK_SECRETS = {"", "change-me-in-env", "changeme", "secret", "test"}


def production_config_errors(cfg: "Settings") -> list[str]:
    """Problems that must block a production start (an exposed, always-on host)."""
    if cfg.app_env != "production":
        return []
    errors: list[str] = []
    if cfg.jwt_secret in WEAK_SECRETS or len(cfg.jwt_secret) < 32:
        errors.append("JWT_SECRET is missing, a placeholder or shorter than 32 characters (run ./xeno.sh init).")
    if cfg.is_sqlite:
        errors.append("DATABASE_URL points at SQLite; production must use PostgreSQL.")
    return errors


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
