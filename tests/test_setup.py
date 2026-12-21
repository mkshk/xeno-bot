"""Provisioning CLI, xeno.sh init, production guards and registration control."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete

from app.core import config as config_module
from app.core.config import Settings, production_config_errors
from app.db.connection import async_session_maker
from app.db.models import User
from app.models.registry import ModelRegistry
from app.setup_models import comfyui_files, main as setup_main, ollama_models, pull_ollama

ROOT = Path(__file__).resolve().parents[1]


# ---------- setup_models ----------

def test_ollama_models_are_unique_and_cover_registry():
    registry = ModelRegistry(ROOT / "config" / "models.yaml")
    tags = ollama_models(registry)
    assert len(tags) == len(set(tags))
    # gemma3:4b backs both a chat and a vision entry but is pulled once.
    assert tags.count("gemma3:4b") == 1
    assert {"qwen3.5:9b-q4_K_M", "qwen3:8b-q4_K_M", "qwen3-vl:8b-instruct-q4_K_M", "qwen3-embedding:0.6b"} <= set(tags)
    assert all(spec.backend == "comfyui" for spec in registry.list() if spec.files)
    assert "umt5_xxl_fp8_e4m3fn_scaled.safetensors" in comfyui_files(registry)


def _pull_transport(fail: set[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/pull"
        name = json.loads(request.content)["model"]
        if name in fail:
            lines = [{"status": "pulling manifest"}, {"error": "pull model manifest: file does not exist"}]
        else:
            lines = [{"status": "pulling manifest"}, {"status": "verifying sha256 digest"}, {"status": "success"}]
        return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())

    return httpx.MockTransport(handler)


def test_pull_ollama_reports_failures():
    out = io.StringIO()
    failed = pull_ollama(["good:1b", "bad:1b"], base_url="http://ollama:11434", transport=_pull_transport({"bad:1b"}), out=out)
    assert failed == ["bad:1b"]
    log = out.getvalue()
    assert "[done] good:1b" in log and "[fail] bad:1b" in log


def test_pull_ollama_treats_http_errors_as_failures():
    transport = httpx.MockTransport(lambda request: httpx.Response(500, text="boom"))
    assert pull_ollama(["x"], base_url="http://o", transport=transport, out=io.StringIO()) == ["x"]


def test_setup_cli_check_and_list(capsys):
    assert setup_main(["check"]) == 0
    assert setup_main(["list"]) == 0
    assert "qwen3:8b" in capsys.readouterr().out


# ---------- production guard ----------

def test_production_rejects_placeholder_secrets():
    weak = Settings(app_env="production", jwt_secret="change-me-in-env", database_url="postgresql+asyncpg://u:p@h/db")
    assert any("JWT_SECRET" in e for e in production_config_errors(weak))
    sqlite = Settings(app_env="production", jwt_secret="x" * 64, database_url="sqlite+aiosqlite:///x.db")
    assert any("SQLite" in e for e in production_config_errors(sqlite))
    good = Settings(app_env="production", jwt_secret="x" * 64, database_url="postgresql+asyncpg://u:p@h/db")
    assert production_config_errors(good) == []
    assert production_config_errors(Settings(app_env="test", jwt_secret="")) == []


# ---------- registration control ----------

async def _register(client, email=None):
    return await client.post(
        "/api/auth/register",
        json={"email": email or f"{uuid4().hex}@example.com", "password": "password123"},
    )


async def test_closed_registration_still_allows_first_owner(client, monkeypatch):
    async with async_session_maker() as session:
        await session.execute(delete(User))
        await session.commit()
    monkeypatch.setattr(config_module.settings, "allow_registration", False)
    first = await _register(client)
    assert first.status_code == 201, first.text
    second = await _register(client)
    assert second.status_code == 403
    monkeypatch.setattr(config_module.settings, "allow_registration", True)
    assert (await _register(client)).status_code == 201


# ---------- xeno.sh init ----------

@pytest.fixture
def sandbox(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(ROOT / "xeno.sh", repo / "xeno.sh")
    shutil.copy(ROOT / ".env.example", repo / ".env.example")
    home = tmp_path / "home"
    home.mkdir()
    return repo, home


def _run_init(repo: Path, home: Path) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    return subprocess.run(["bash", str(repo / "xeno.sh"), "init"], cwd=repo, env=env, capture_output=True, text=True)


def _env(repo: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in (repo / ".env").read_text().splitlines() if "=" in line and not line.startswith("#"))


def test_init_generates_secrets_and_data_dirs(sandbox):
    repo, home = sandbox
    result = _run_init(repo, home)
    assert result.returncode == 0, result.stderr
    env = _env(repo)
    assert env["XENO_DATA_DIR"] == str(home / "ai-data")
    for key in ("POSTGRES_PASSWORD", "JWT_SECRET", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
        assert len(env[key]) >= 16, key
    assert len(env["JWT_SECRET"]) >= 32
    for sub in ("postgres", "ollama/models", "comfyui/models", "seaweedfs", "ocr/paddlex"):
        assert (home / "ai-data" / sub).is_dir()
    assert oct((repo / ".env").stat().st_mode & 0o777) == "0o600"
    # Secrets are never echoed to the terminal.
    assert env["POSTGRES_PASSWORD"] not in result.stdout + result.stderr


def test_init_is_idempotent_and_keeps_existing_db_password(sandbox):
    repo, home = sandbox
    (repo / ".env").write_text("XENO_DATA_DIR=%s\nPOSTGRES_PASSWORD=keep-me\nJWT_SECRET=change-me-in-env\n" % (home / "d"))
    assert _run_init(repo, home).returncode == 0
    first = _env(repo)
    assert first["POSTGRES_PASSWORD"] == "keep-me"
    assert first["JWT_SECRET"] != "change-me-in-env"
    assert first["XENO_DATA_DIR"] == str(home / "d")
    assert _run_init(repo, home).returncode == 0
    assert _env(repo) == first
    keys = [line.split("=", 1)[0] for line in (repo / ".env").read_text().splitlines() if "=" in line]
    assert len(keys) == len(set(keys)), "init duplicated keys"


def test_init_adopts_legacy_comfyui_models(sandbox):
    repo, home = sandbox
    legacy = repo / "ComfyUI" / "models"
    (legacy / "vae").mkdir(parents=True)
    (legacy / "vae" / "wan_2.1_vae.safetensors").write_bytes(b"weights")
    cache = home / ".cache" / "blob"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"sd15")
    (legacy / "checkpoints").mkdir()
    (legacy / "checkpoints" / "v1-5-pruned-emaonly.safetensors").symlink_to(cache)
    assert _run_init(repo, home).returncode == 0
    models = home / "ai-data" / "comfyui" / "models"
    assert (models / "vae" / "wan_2.1_vae.safetensors").read_bytes() == b"weights"
    adopted = models / "checkpoints" / "v1-5-pruned-emaonly.safetensors"
    assert adopted.read_bytes() == b"sd15" and not adopted.is_symlink()
    assert not (legacy / "vae" / "wan_2.1_vae.safetensors").exists()
    assert cache.exists(), "the HF cache original must survive"


# ---------- schema drift ----------

async def test_schema_drift_detects_legacy_tables(tmp_path):
    from sqlalchemy import text

    from app.db.connection import build_engine, init_db, schema_drift
    from app.db.models import SCHEMA

    eng = build_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
    try:
        await init_db(eng)
        assert await schema_drift(eng) == []
        async with eng.begin() as conn:
            await conn.execute(text(f"DROP TABLE {SCHEMA}.document_chunks"))
            await conn.execute(text(f"DROP TABLE {SCHEMA}.documents"))
            await conn.execute(text(f"CREATE TABLE {SCHEMA}.documents (id TEXT PRIMARY KEY, title TEXT)"))
        drift = await schema_drift(eng)
        assert any("documents lacks column user_id" in d for d in drift)
        assert any("missing table" in d and "document_chunks" in d for d in drift)
    finally:
        await eng.dispose()
