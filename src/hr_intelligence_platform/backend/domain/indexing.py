"""Index compatibility and leased ingestion values."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, FiniteFloat, NonNegativeInt, PositiveInt

from . import Contract, Text
from .identity import TrustedScope


FailureReason = Literal["encrypted", "image_only", "invalid_pdf", "limit_exceeded", "unavailable"]


class IndexingProfile(Contract):
    """Embedding and chunking revisions used to build an index generation."""

    model: Text
    dimensions: PositiveInt
    chunker_version: Text


class Submission(Contract):
    """Identifiers returned after atomic document, version and job submission."""

    document_id: UUID
    version_id: UUID
    job_id: UUID


class Lease(Contract):
    """Scoped, expiring authority for writes to a claimed job."""

    submission: Submission
    scope: TrustedScope
    token: UUID = Field(repr=False)
    expires_at: AwareDatetime


class IndexedChunk(Contract):
    """A page-local chunk and its embedding for staged publication."""

    page: PositiveInt
    ordinal: NonNegativeInt
    text: Text
    embedding: Annotated[tuple[FiniteFloat, ...], Field(min_length=1)]
