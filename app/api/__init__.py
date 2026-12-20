from app.api.agent import router as agent_router
from app.api.chat import router as chat_router
from app.api.embeddings import router as embeddings_router
from app.api.images import router as images_router
from app.api.models import router as models_router
from app.api.resources import router as resources_router
from app.api.videos import router as videos_router
from app.api.vision import router as vision_router

__all__ = [
    "chat_router",
    "vision_router",
    "embeddings_router",
    "images_router",
    "videos_router",
    "models_router",
    "resources_router",
    "agent_router",
]
