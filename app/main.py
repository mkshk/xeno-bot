from fastapi import FastAPI

from app.api.agent import router as agent_router
from app.api.chat import router as chat_router
from app.api.embeddings import router as embeddings_router
from app.api.images import router as images_router
from app.api.models import router as models_router
from app.api.resources import router as resources_router
from app.api.videos import router as videos_router
from app.api.vision import router as vision_router
from app.core.config import settings

app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
)

app.include_router(chat_router, prefix="/api")
app.include_router(vision_router, prefix="/api")
app.include_router(embeddings_router, prefix="/api")
app.include_router(images_router, prefix="/api")
app.include_router(videos_router, prefix="/api")
app.include_router(models_router, prefix="/api")
app.include_router(resources_router, prefix="/api")
app.include_router(agent_router, prefix="/api")


@app.get("/")
async def root():
    return {
        "name": settings.app_name,
        "status": "online",
    }


@app.get("/health")
async def health():
    return {
        "status": "healthy",
    }
