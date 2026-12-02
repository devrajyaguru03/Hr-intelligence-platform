"""Validated operator policy and content-free retention results."""

from pydantic import BaseModel, ConfigDict, Field


class RetentionPolicy(BaseModel):
    """Require an explicit 1–36,500 day lifetime and a bounded version/cache batch."""

    model_config = ConfigDict(frozen=True, strict=True, extra='forbid')

    days: int = Field(ge=1, le=36500)
    batch_size: int = Field(default=25, ge=1, le=100)


class RetentionResult(BaseModel):
    """Counts committed by one cleanup transaction; no content or object identifiers."""

    model_config = ConfigDict(frozen=True, strict=True, extra='forbid')

    versions: int = Field(ge=0, le=100)
    embeddings: int = Field(ge=0, le=100)
