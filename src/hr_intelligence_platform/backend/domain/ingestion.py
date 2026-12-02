"""Private source values for a currently authorized ingestion lease."""

from typing import Annotated, Self

from pydantic import Field, model_validator

from . import Contract
from .indexing import IndexingProfile


class IngestionSource(Contract):
    """Bounded immutable PDF bytes and their database-owned indexing profile."""

    pdf: Annotated[bytes, Field(min_length=5, max_length=10 * 1024 * 1024, repr=False)]
    profile: IndexingProfile

    @model_validator(mode="after")
    def validate_signature(self) -> Self:
        """Reject invalid PDF signatures without exposing source contents."""
        if not self.pdf.startswith(b"%PDF-"):
            raise ValueError("Invalid PDF source")
        return self
