"""Question outcomes and their evidence requirements."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from . import Contract, Text
from .evidence import DocumentEvidence, ReportEvidence
from .document_agent import DocumentClaim
from .metrics import ReportRow, ReportSpec

Branch = Literal["document", "sql"]
Route = Literal["document", "sql", "both", "clarify"]
QuestionMode = Literal["auto", "document", "sql", "both"]
Status = Literal["complete", "partial", "clarification", "insufficient_evidence"]


class RoutingDecision(Contract):
    """Untrusted router output; ambiguity always forces clarification."""

    route: Route
    ambiguities: tuple[Literal["date", "entity", "metric"], ...] = ()

    @model_validator(mode="after")
    def validate_ambiguity(self) -> Self:
        """Reject execution decisions with unresolved dates, entities or metrics."""
        if self.ambiguities and self.route != "clarify":
            raise ValueError("Ambiguous requests require clarification")
        return self


class QuestionCommand(Contract):
    """Bounded request with no client-controlled identity or permissions."""

    question: Text = Field(repr=False)
    mode: QuestionMode = "auto"

    @model_validator(mode="after")
    def validate_question(self) -> Self:
        """Reject NUL and invalid/oversized UTF-8 before any provider call."""
        try:
            valid = "\x00" not in self.question and len(self.question.encode("utf-8")) <= 8192
        except UnicodeError:
            valid = False
        if not valid:
            raise ValueError("Invalid question")
        return self


class ExecutionError(Contract):
    """Content-free branch failure; distinct from final answer error mapping."""

    branch: Branch
    reason: Literal["timeout", "unavailable", "unsupported_metric", "insufficient_evidence",
                    "denied", "limit_exceeded", "budget_exceeded", "invalid_tool"]


class QuestionExecution(Contract):
    """Merged agent evidence for downstream synthesis, not a verified final answer.

    Complete means all requested sources supplied evidence. No model prose is
    published by this orchestration boundary.
    """

    run_id: UUID
    route: Route
    status: Status
    document_evidence: Annotated[tuple[DocumentEvidence, ...], Field(max_length=8)] = Field(default=(), repr=False)
    report_evidence: Annotated[tuple[ReportEvidence, ...], Field(max_length=4)] = Field(default=(), repr=False)
    branch_errors: tuple[ExecutionError, ...] = ()
    clarification: Literal["Please specify the dates, entities and metric you mean."] | None = None

    @model_validator(mode="after")
    def validate_execution(self) -> Self:
        """Reject inconsistent source/status combinations and duplicate failures."""
        sources = set()
        if self.document_evidence:
            sources.add("document")
        if self.report_evidence:
            sources.add("sql")
        failures = {error.branch for error in self.branch_errors}
        if len(failures) != len(self.branch_errors) or sources & failures:
            raise ValueError("Conflicting branch outcomes")
        if self.route == "clarify":
            if self.status != "clarification" or not self.clarification or sources or failures:
                raise ValueError("Clarification cannot contain source results")
        else:
            expected = {"document", "sql"} if self.route == "both" else {self.route}
            if sources | failures != expected or self.clarification is not None:
                raise ValueError("Branch outcomes must match the route")
            status = "complete" if sources == expected else "partial" if sources else "insufficient_evidence"
            if self.status != status:
                raise ValueError("Status must match branch outcomes")
        return self


class BranchError(Contract):
    """Public, bounded reason an evidence source could not answer."""

    branch: Branch
    reason: Literal["timeout", "unavailable", "unsupported_metric", "insufficient_evidence"]


class ReportClaim(Contract):
    """Untrusted selection with explicit report semantics and exact numeric row."""

    report_index: Annotated[int, Field(strict=True, ge=0, lt=4)]
    row_index: Annotated[int, Field(strict=True, ge=0, lt=100)]
    spec: ReportSpec = Field(repr=False)
    unit: Text
    row: ReportRow = Field(repr=False)


class AnswerDraft(Contract):
    """Bounded selections only; arbitrary model-written answer prose is forbidden."""

    abstain: Annotated[bool, Field(strict=True)]
    document_claims: Annotated[tuple[DocumentClaim, ...], Field(max_length=8)] = Field(default=(), repr=False)
    report_claims: Annotated[tuple[ReportClaim, ...], Field(max_length=16)] = Field(default=(), repr=False)


class QuestionOutcome(Contract):
    """Public answer, clarification or abstention for one question run."""

    run_id: UUID
    route: Route
    status: Status
    answer: Text = Field(repr=False)
    document_evidence: Annotated[tuple[DocumentEvidence, ...], Field(max_length=8)] = Field(default=(), repr=False)
    report_evidence: Annotated[tuple[ReportEvidence, ...], Field(max_length=4)] = Field(default=(), repr=False)
    branch_errors: Annotated[tuple[BranchError, ...], Field(max_length=2)] = ()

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
        if len(failed) != len(self.branch_errors):
            raise ValueError("Duplicate branch failures")
        if not (sources | failed) <= routed or sources & failed:
            raise ValueError("Evidence and branch errors must agree with the route")
        if (self.status == "clarification") != (self.route == "clarify"):
            raise ValueError("Clarification requires the clarify route")
        if self.status == "complete" and sources != routed:
            raise ValueError("Complete answers require evidence from each routed branch")
        if self.status == "partial" and not (sources and failed):
            raise ValueError("Partial answers require evidence and a branch failure")
        if self.status == "clarification" and (sources or failed):
            raise ValueError("Clarification cannot contain source results")
        if self.status == "insufficient_evidence" and sources:
            raise ValueError("Abstention cannot contain answer evidence")
        return self
