"""Evidence returned by scope-aware passage and report readers."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from . import Contract, Text
from .metrics import ReportRow, ReportSpec


class PageRef(Contract):
    """Coordinates for resolving a citation against the visible version."""

    document_id: UUID
    document_version_id: UUID
    page: Annotated[int, Field(strict=True, ge=1)]


class DocumentEvidence(PageRef):
    """Citable excerpt from one indexed chunk on one page."""

    chunk_id: UUID
    excerpt: Text


class ReportEvidence(Contract):
    """A report result, its exact inputs, unit and observation time."""

    spec: ReportSpec
    catalog_version: Literal["v1"] = "v1"
    unit: Text
    rows: Annotated[tuple[ReportRow, ...], Field(max_length=100)]
    observed_at: AwareDatetime
