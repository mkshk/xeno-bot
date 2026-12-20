import os
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Local AI Server"
    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    ollama_base_url: str = "http://ollama:11434"

    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "ai_server"
    postgres_user: str = "ai_admin"
    postgres_password: str = ""

    comfyui_host: str = "comfyui" if os.path.exists("/.dockerenv") else "127.0.0.1"
    comfyui_port: int = 8188

    generated_dir: Path = Path("/app/generated") if os.path.exists("/app") else Path(__file__).resolve().parents[2] / "generated"

    @classmethod
    def load_postgres_credentials(cls) -> str:
        creds_path = Path.home() / ".config" / "ai-server" / "postgres.env"
        if creds_path.exists():
            from dotenv import load_dotenv
            load_dotenv(creds_path)
            return os.getenv("POSTGRES_PASSWORD", "")
        return os.getenv("POSTGRES_PASSWORD", "")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
if not settings.postgres_password:
    settings.postgres_password = Settings.load_postgres_credentials()
