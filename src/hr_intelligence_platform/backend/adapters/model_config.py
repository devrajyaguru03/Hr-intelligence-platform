"""Startup settings for the approved model candidates."""

from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import Field, SecretStr, ValidationError

from ..domain import Contract
from ..domain.indexing import IndexingProfile

PROMPT_REVISION = "hr-answer-v2"
GoogleChatId = Literal["gemini-3.8-flash"]
GOOGLE_CHAT_MODEL: GoogleChatId = "gemini-3.8-flash"
GOOGLE_THINKING_LEVEL = "low"
GroqChatId = Literal["openai/gpt-oss-20b", "openai/gpt-oss-120b"]


class ModelConfigurationError(RuntimeError):
    """Model startup could not proceed with the supplied settings."""


class ModelConfig(Contract):
    """Validate pilot candidates and bound each model operation."""

    google_chat: GoogleChatId = GOOGLE_CHAT_MODEL
    groq_chat: GroqChatId | None = None
    google_embedding: Literal["gemini-embedding-001"] = "gemini-embedding-001"
    dimensions: Literal[768, 1536] = 768
    attempt_seconds: Annotated[float, Field(gt=0, le=8, strict=True)] = 6.0
    max_attempts: Annotated[int, Field(ge=1, le=2, strict=True)] = 2
    max_output_tokens: Annotated[int, Field(ge=128, le=2048, strict=True)] = 1024
    batch_size: Annotated[int, Field(ge=1, le=16, strict=True)] = 16

    def profile(self, chunker_version: str) -> IndexingProfile:
        """Return the index profile matching these embedding settings."""
        return IndexingProfile(
            model=self.google_embedding, dimensions=self.dimensions, chunker_version=chunker_version,
        )


def model_config_from_environment(
    environment: Mapping[str, str], *, chat: bool,
) -> ModelConfig | None:
    """Load opt-in settings, raising a safe configuration error for invalid values."""
    enabled = environment.get("HR_MODELS_ENABLED", "0")
    if enabled == "0":
        return None
    if enabled != "1":
        raise ModelConfigurationError("HR_MODELS_ENABLED must be 0 or 1")

    values = {}
    if chat:
        for variable, field in (("HR_GOOGLE_CHAT_MODEL", "google_chat"), ("HR_GROQ_CHAT_MODEL", "groq_chat")):
            if variable in environment:
                values[field] = environment[variable]
    try:
        if "HR_EMBEDDING_DIMENSIONS" in environment:
            values["dimensions"] = int(environment["HR_EMBEDDING_DIMENSIONS"])
        return ModelConfig.model_validate(values)
    except (ValidationError, ValueError):
        raise ModelConfigurationError("Invalid model candidate or embedding dimension") from None


def model_key(environment: Mapping[str, str], variable: str) -> SecretStr:
    """Return a configured process secret or raise an error naming only its setting."""
    value = environment.get(variable, "")
    if not value or not value.isascii() or any(not 33 <= ord(char) <= 126 for char in value):
        raise ModelConfigurationError(f"Missing or invalid {variable}")
    return SecretStr(value)
