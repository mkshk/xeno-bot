import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.agent import router as agent_router
from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.documents import router as documents_router
from app.api.files import router as files_router
from app.api.generation_routes import images_router, jobs_router, videos_router
from app.api.memories import router as memories_router
from app.api.models import router as models_router
from app.api.system import router as system_router
from app.api.usage import router as usage_router
from app.core.config import production_config_errors, settings
from app.core.runtime import Runtime, get_runtime
from app.db.connection import async_session_maker, ensure_gpu_lock_row, init_db, schema_drift

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("xeno")


def create_app(runtime: Runtime | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        problems = production_config_errors(settings)
        if problems:
            raise RuntimeError("Refusing to start in production: " + " ".join(problems))
        active_runtime = runtime or get_runtime()
        app.state.runtime = active_runtime
        if settings.app_env == "development" or settings.is_sqlite:
            await init_db()
        drift = await schema_drift()
        if drift:
            raise RuntimeError(
                "Database schema does not match the application (likely tables from an older version): "
                + "; ".join(drift[:10])
                + ". Back up and reset with: ./xeno.sh backup && ./xeno.sh reset-db"
            )
        async with async_session_maker() as session:
            await ensure_gpu_lock_row(session)
        # Single API process: a lock held at boot is a leftover of the previous
        # process. Then re-attach to (or settle) jobs that process left running.
        if await active_runtime.scheduler.reset():
            logger.info("Cleared GPU lock left by the previous API process")
        try:
            await active_runtime.generation.recover()
        except Exception as exc:  # noqa: BLE001 - never block startup on recovery
            logger.exception("Generation job recovery failed: %s", exc)
        # Preload the default chat + embedding models and re-prime the prompt
        # caches of recently active conversations, so the first chat is not cold.
        warmer = active_runtime.warmer
        active_runtime.spawn(warmer.warm_with_primes(warmer.default_targets(), reason="startup"))
        try:
            await active_runtime.storage.ensure_bucket()
        except Exception as exc:  # noqa: BLE001 - storage may come up slightly later
            logger.warning("Storage bucket check failed at startup: %s", exc)
        yield
        await active_runtime.shutdown()

    app = FastAPI(title="Xeno", version="2.0.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    for router in (
        auth_router,
        models_router,
        chat_router,
        agent_router,
        images_router,
        videos_router,
        jobs_router,
        documents_router,
        memories_router,
        files_router,
        system_router,
        usage_router,
    ):
        app.include_router(router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "app": settings.app_name}

    frontend_dir = Path(settings.frontend_dir)
    if (frontend_dir / "index.html").exists():
        app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="static")

        @app.get("/")
        async def index() -> FileResponse:
            return FileResponse(frontend_dir / "index.html")

    return app


app = create_app()
