"""Immutable SQL branch outcomes; numeric evidence never comes from model prose."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from . import Contract
from .evidence import ReportEvidence

SQL_PROMPT_REVISION = "sql-agent-v1-evidence-only"
SQLAgentStatus = Literal["candidate", "unsupported", "clarification", "insufficient_evidence",
                         "budget_exceeded", "timeout", "unavailable", "invalid_tool", "denied",
                         "limit_exceeded"]


class SQLDraft(Contract):
    """Untrusted selection of zero-based report indices from this run only."""

    outcome: Literal["reports", "unsupported", "clarification", "insufficient_evidence"]
    report_indices: Annotated[tuple[Annotated[int, Field(strict=True, ge=0, le=3)], ...],
                              Field(max_length=4)] = ()


class SQLToolCall(Contract):
    """Content-free execution record: no filters, question, rows or identity."""

    name: Literal["list_metrics", "run_report"]
    outcome: Literal["ok", "invalid", "unsupported", "denied", "unavailable", "limit_exceeded"]


class SQLAgentResult(Contract):
    """Verified branch evidence or an explicit failure, never a final mixed answer."""

    run_id: UUID
    status: SQLAgentStatus
    evidence: Annotated[tuple[ReportEvidence, ...], Field(max_length=4)] = Field(default=(), repr=False)
    calls: Annotated[tuple[SQLToolCall, ...], Field(max_length=4)] = ()
