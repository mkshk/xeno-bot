from abc import ABC, abstractmethod
from typing import Any


class BaseBackend(ABC):
    def __init__(self, model_config: dict[str, Any]):
        self.model_config = model_config
        self.model_id = model_config.get("id")
        self.device = model_config.get("device", "auto")

    @abstractmethod
    async def generate(self, **kwargs) -> dict[str, Any]:
        pass

    @abstractmethod
    async def load(self) -> None:
        pass

    @abstractmethod
    async def unload(self) -> None:
        pass

    @abstractmethod
    def is_loaded(self) -> bool:
        pass
