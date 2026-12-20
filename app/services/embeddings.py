import logging

from app.core.config import settings
from app.models.registry import ModelRegistry, get_registry
from app.services.ollama_client import OllamaClient, OllamaError

logger = logging.getLogger(__name__)


class EmbeddingError(RuntimeError):
    pass


class EmbeddingService:
    def __init__(
        self,
        ollama: OllamaClient,
        registry: ModelRegistry | None = None,
        batch_size: int = 32,
        expected_dim: int | None = None,
    ):
        self.ollama = ollama
        self.registry = registry or get_registry()
        self.batch_size = batch_size
        self.expected_dim = expected_dim or settings.embedding_dim
        self.last_model: str | None = None

    async def embed(self, texts: list[str], model_id: str | None = None) -> list[list[float]]:
        if not texts:
            return []
        chain = self.registry.resolve_chain("embeddings", model_id)
        errors: list[str] = []
        for spec in chain:
            try:
                vectors: list[list[float]] = []
                for start in range(0, len(texts), self.batch_size):
                    batch = texts[start : start + self.batch_size]
                    vectors.extend(await self.ollama.embed(spec.model or spec.id, batch))
                bad = next((v for v in vectors if len(v) != self.expected_dim), None)
                if bad is not None:
                    raise EmbeddingError(
                        f"Embedding model {spec.id} returned dim {len(bad)}, but the vector index uses dim {self.expected_dim}. "
                        "Use a 1024-dim embedding model or re-embed the index."
                    )
                self.last_model = spec.id
                return vectors
            except (OllamaError, EmbeddingError) as exc:
                errors.append(f"{spec.id}: {exc}")
                logger.warning("Embedding fallback after %s failed: %s", spec.id, exc)
                if isinstance(exc, EmbeddingError) and "vector index uses dim" in str(exc):
                    raise
        raise EmbeddingError("All embedding models failed: " + "; ".join(errors))

    async def embed_query(self, text: str, model_id: str | None = None) -> list[float]:
        vectors = await self.embed([text], model_id=model_id)
        return vectors[0]
