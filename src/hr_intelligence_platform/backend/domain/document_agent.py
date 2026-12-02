"""Unverified document-branch candidates and bounded execution records."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from . import Contract
from .evidence import DocumentEvidence


class DocumentToolCall(Contract):
    """An attempted approved operation; arguments stay local and out of telemetry."""

    name: Literal["search_passages", "get_page"]
    arguments: dict[str, str | int] = Field(repr=False)
    outcome: Literal["ok", "invalid", "inaccessible", "unavailable"]


class DocumentAgentSpan(Contract):
    """Content-free operation timings safe for the LangSmith exporter."""

    name: Literal["model", "search_passages", "get_page"]
    offset_seconds: Annotated[float, Field(ge=0)]
    duration_seconds: Annotated[float, Field(ge=0)]
    outcome: Literal["complete", "failed"]


class DocumentAgentResult(Contract):
    """Candidate for the question verifier, never a verified public answer."""

    run_id: UUID
    status: Literal["candidate", "insufficient_evidence", "budget_exceeded", "timeout",
                    "unavailable", "invalid_tool"]
    candidate: str = Field(default="", max_length=8192, repr=False)
    evidence: Annotated[tuple[DocumentEvidence, ...], Field(max_length=8)] = Field(default=(), repr=False)
    calls: Annotated[tuple[DocumentToolCall, ...], Field(max_length=4)] = Field(default=(), repr=False)
    spans: Annotated[tuple[DocumentAgentSpan, ...], Field(max_length=10)] = ()
