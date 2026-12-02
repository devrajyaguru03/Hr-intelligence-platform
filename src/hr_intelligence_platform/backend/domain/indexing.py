"""Index compatibility and leased ingestion values."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, FiniteFloat, NonNegativeInt, PositiveInt, model_validator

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
    text: Annotated[str, Field(min_length=1, max_length=8192, repr=False)]
    embedding: Annotated[tuple[FiniteFloat, ...], Field(min_length=1, repr=False)]

    @model_validator(mode="after")
    def validate_text(self) -> Self:
        """Preserve source whitespace while rejecting blank or invalid Unicode text."""
        if not self.text.strip():
            raise ValueError("Chunk text must be nonblank")
        try:
            self.text.encode("utf-8")
        except UnicodeError:
            raise ValueError("Invalid chunk text") from None
        return self


class JobStatus(Submission):
    """Job progress, page coverage and a public terminal failure code."""

    state: Literal["queued", "running", "complete", "failed", "superseded"]
    total_pages: PositiveInt | None = None
    extracted_pages: tuple[PositiveInt, ...] = ()
    indexed_chunks: NonNegativeInt = 0
    reason: FailureReason | None = None

    @model_validator(mode="after")
    def validate_progress(self) -> Self:
        """Return validated progress or raise ValueError for inconsistent coverage."""
        if (self.state == "failed") != (self.reason is not None):
            raise ValueError("A failed job requires a terminal reason")
        if self.extracted_pages and (
            self.total_pages is None or max(self.extracted_pages) > self.total_pages
            or len(set(self.extracted_pages)) != len(self.extracted_pages)
        ):
            raise ValueError("Page coverage must identify distinct pages within the document")
        return self
