"""Response payloads for document submission, progress and citation lookup."""

from typing import Literal, Self

from pydantic import NonNegativeInt, PositiveInt, model_validator

from ..domain import Contract, Text
from ..domain.evidence import PageRef
from ..domain.indexing import FailureReason, Submission

UploadAccepted = Submission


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


class PageExcerpt(PageRef):
    """Authorized excerpt returned when a caller opens a citation."""

    excerpt: Text
