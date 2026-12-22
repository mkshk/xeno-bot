"""Local models: roles from the policy, clients for Ollama and OpenAI-compatible servers, schema conversion."""
from .config import ModelConfig, ModelConfigError, Role, check_local

__all__ = ["ModelConfig", "ModelConfigError", "Role", "check_local"]
