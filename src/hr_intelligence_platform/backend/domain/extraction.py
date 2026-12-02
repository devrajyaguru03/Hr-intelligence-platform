"""Immutable, bounded PDF extraction and page-local chunk contracts."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from . import Contract
from .indexing import FailureReason

MAX_CHUNK_BYTES = 2048
MAX_CHUNK_TOKENS = 600


class ExtractionLimits(Contract):
    """Operator-selected limits, capped at the pilot's supported maximums."""

    max_bytes: Annotated[int, Field(strict=True, gt=0, le=10 * 1024 * 1024)] = 10 * 1024 * 1024
    max_pages: Annotated[int, Field(strict=True, gt=0, le=1000)] = 200
    max_page_text_bytes: Annotated[int, Field(strict=True, gt=0, le=1024 * 1024)] = 256 * 1024
    max_text_bytes: Annotated[int, Field(strict=True, gt=0, le=8 * 1024 * 1024)] = 4 * 1024 * 1024
    max_stream_bytes: Annotated[int, Field(strict=True, gt=0, le=16 * 1024 * 1024)] = 8 * 1024 * 1024
    memory_bytes: Annotated[int, Field(strict=True, ge=64 * 1024 * 1024, le=1024**3)] = 512 * 1024 * 1024
    cpu_seconds: Annotated[int, Field(strict=True, gt=0, le=30)] = 10
    wall_seconds: Annotated[float, Field(strict=True, gt=0, le=60)] = 15.0


class ExtractedPage(Contract):
    """Source text from one one-based PDF page; content is excluded from repr."""

    page: Annotated[int, Field(strict=True, gt=0, le=1000)]
    text: Annotated[str, Field(min_length=1, max_length=1024 * 1024, repr=False)]

    @model_validator(mode="after")
    def validate_text(self) -> Self:
        """Reject blank text and invalid Unicode without exposing its contents."""
        if not self.text.strip():
            raise ValueError("Page text must be nonblank")
        try:
            self.text.encode("utf-8")
        except UnicodeError:
            raise ValueError("Invalid page text") from None
        return self


class ExtractionResult(Contract):
    """Explicit outcome and actual text coverage, including before a failure."""

    status: Literal["complete", "partial", "failed"]
    total_pages: Annotated[int, Field(strict=True, gt=0)] | None = None
    pages: Annotated[tuple[ExtractedPage, ...], Field(max_length=1000, repr=False)] = ()
    reason: FailureReason | None = None

    @property
    def extracted_pages(self) -> tuple[int, ...]:
        """Return the ordered, one-based pages which yielded readable text."""
        return tuple(page.page for page in self.pages)

    @model_validator(mode="after")
    def validate_coverage(self) -> Self:
        """Reject inconsistent outcomes or unordered/out-of-range coverage."""
        numbers = self.extracted_pages
        if (self.status == "failed") != (self.reason is not None):
            raise ValueError("Failed extraction requires a reason")
        if numbers and (self.total_pages is None or numbers[-1] > self.total_pages
                        or numbers != tuple(sorted(set(numbers)))):
            raise ValueError("Invalid page coverage")
        if self.status != "failed":
            if not numbers or self.total_pages is None:
                raise ValueError("Successful extraction requires text coverage")
            if (self.status == "complete") != (len(numbers) == self.total_pages):
                raise ValueError("Extraction status does not match coverage")
        return self


class TextChunk(Contract):
    """An unembedded source substring with one-based page and zero-based ordinal."""

    page: Annotated[int, Field(strict=True, gt=0, le=1000)]
    ordinal: Annotated[int, Field(strict=True, ge=0)]
    text: Annotated[str, Field(min_length=1, max_length=MAX_CHUNK_BYTES, repr=False)]
    token_count: Annotated[int, Field(strict=True, gt=0, le=MAX_CHUNK_TOKENS)]

    @model_validator(mode="after")
    def validate_bytes(self) -> Self:
        """Enforce the existing Google embedding adapter's 2 KiB input cap."""
        if not self.text.strip() or len(self.text.encode("utf-8")) > MAX_CHUNK_BYTES:
            raise ValueError("Invalid chunk text")
        return self
