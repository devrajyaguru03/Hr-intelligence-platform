"""Content-free operational records: arbitrary metadata is deliberately unsupported."""

from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, model_validator

from . import Contract

Operation = Literal["http_request", "ingestion", "question-workflow", "document-agent", "sql-agent",
                    "route", "execute", "clarify", "merge", "extract", "chunk", "embed", "stage",
                    "publish", "failed", "model", "search_passages", "get_page", "list_metrics", "run_report"]
Outcome = Literal["complete", "failed", "cancelled", "denied", "partial", "clarification",
                  "insufficient_evidence", "retry", "lease_lost", "idle"]
Count = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]


class TokenUsage(Contract):
    """Provider-reported counts only; absent usage is unknown, never invented zero."""

    input_tokens: Count
    output_tokens: Count
    total_tokens: Count

    @model_validator(mode="after")
    def consistent_counts(self) -> Self:
        """Reject impossible provider totals, including fabricated negative/boolean counts."""
        if self.total_tokens < self.input_tokens + self.output_tokens:
            raise ValueError("Invalid token usage total")
        return self


class OperationSpan(Contract):
    """Safe operation coordinates and measurements, without payload/error fields."""

    span_id: UUID
    parent_id: UUID
    name: Operation
    start: AwareDatetime
    end: AwareDatetime
    outcome: Outcome
    usage: TokenUsage | None = None
    role: Literal["route", "document", "sql", "synthesis", "ingestion"]


class OperationalTrace(Contract):
    """One bounded, immutable export unit with server-generated correlation identity."""

    correlation_id: UUID
    trace_id: UUID = Field(default_factory=uuid4)
    name: Literal["http_request", "ingestion"]
    start: AwareDatetime
    end: AwareDatetime
    outcome: Outcome
    spans: Annotated[tuple[OperationSpan, ...], Field(max_length=256)] = ()
    dropped_spans: Count = 0
    embedding_dimensions: Literal[768, 1536] | None = None
