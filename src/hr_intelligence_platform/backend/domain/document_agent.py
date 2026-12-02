"""Extractive document-branch contracts and bounded execution records."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from . import Contract
from .evidence import DocumentEvidence

DOCUMENT_PROMPT_REVISION = "document-agent-v2-extractive"


class DocumentClaim(Contract):
    """Model-selected complete source statement and its run-local chunk identity."""

    chunk_id: UUID
    quote: Annotated[str, Field(strict=True, min_length=1, max_length=4096)] = Field(repr=False)


class DocumentDraft(Contract):
    """Untrusted final JSON; the verifier discards all claims on abstention."""

    abstain: Annotated[bool, Field(strict=True)]
    claims: Annotated[tuple[DocumentClaim, ...], Field(max_length=8)]


class VerifiedDocumentAnswer(Contract):
    """Source quotations with application-rendered citations, or a safe abstention."""

    status: Literal["supported", "insufficient_evidence"]
    answer: str = Field(max_length=8192, repr=False)
    evidence: tuple[DocumentEvidence, ...] = Field(default=(), repr=False)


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
    """Provenance-checked branch candidate, not a complete question-workflow answer."""

    run_id: UUID
    status: Literal["candidate", "insufficient_evidence", "budget_exceeded", "timeout",
                    "unavailable", "invalid_tool"]
    candidate: str = Field(default="", max_length=8192, repr=False)
    evidence: Annotated[tuple[DocumentEvidence, ...], Field(max_length=8)] = Field(default=(), repr=False)
    calls: Annotated[tuple[DocumentToolCall, ...], Field(max_length=4)] = Field(default=(), repr=False)
    spans: Annotated[tuple[DocumentAgentSpan, ...], Field(max_length=10)] = ()
