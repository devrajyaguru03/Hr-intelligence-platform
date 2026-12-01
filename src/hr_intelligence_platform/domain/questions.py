"""Question outcomes and their evidence requirements."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from . import Contract, Text
from .evidence import DocumentEvidence, ReportEvidence

Branch = Literal["document", "sql"]
Route = Literal["document", "sql", "both", "clarify"]
Status = Literal["complete", "partial", "clarification", "insufficient_evidence"]


class BranchError(Contract):
    """Public, bounded reason an evidence source could not answer."""

    branch: Branch
    reason: Literal["timeout", "unavailable", "unsupported_metric"]


class QuestionOutcome(Contract):
    """Public answer, clarification or abstention for one question run."""

    run_id: UUID
    route: Route
    status: Status
    answer: Text
    document_evidence: Annotated[tuple[DocumentEvidence, ...], Field(max_length=8)] = ()
    report_evidence: tuple[ReportEvidence, ...] = ()
    branch_errors: tuple[BranchError, ...] = ()

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        """Return the outcome or raise ValueError for conflicting evidence or status."""
        sources = set()
        if self.document_evidence:
            sources.add("document")
        if self.report_evidence:
            sources.add("sql")
        routed = {"document", "sql"} if self.route == "both" else {self.route}
        failed = {error.branch for error in self.branch_errors}
        if not (sources | failed) <= routed or sources & failed:
            raise ValueError("Evidence and branch errors must agree with the route")
        if (self.status == "clarification") != (self.route == "clarify"):
            raise ValueError("Clarification requires the clarify route")
        if self.status == "complete" and sources != routed:
            raise ValueError("Complete answers require evidence from each routed branch")
        if self.status == "partial" and not (sources and failed):
            raise ValueError("Partial answers require evidence and a branch failure")
        return self
