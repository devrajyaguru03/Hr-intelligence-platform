"""Deterministic external-service replacements for enforcement runs, never quality claims."""

from datetime import date
from json import dumps
from re import split
from uuid import UUID

from hr_intelligence_platform.backend.application.ports import PassageReader, ReportReader
from hr_intelligence_platform.backend.domain.document_agent import DocumentAgentResult
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile
from hr_intelligence_platform.backend.domain.metrics import DimensionValue, Period, ReportSpec
from hr_intelligence_platform.backend.domain.questions import QuestionExecution, RoutingDecision
from hr_intelligence_platform.backend.domain.sql_agent import SQLAgentResult


class SyntheticEmbeddings:
    """Use a constant compatible vector to test storage wiring without provider calls."""

    def embed(self, profile: IndexingProfile, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """Return deterministic vectors; these do not measure semantic retrieval quality."""
        return tuple(self.embed_query(profile, text) for text in texts)

    def embed_query(self, profile: IndexingProfile, query: str) -> tuple[float, ...]:
        """Return a finite nonzero vector in the requested profile space."""
        return (1.0,) + (0.0,) * (profile.dimensions - 1)


class ScriptedRouter:
    """Classify a small synthetic vocabulary without reading expected case labels."""

    async def decide(self, question: str, *, remaining_seconds: float) -> RoutingDecision:
        """Return scripted routing to exercise graph boundaries, not model accuracy."""
        text = question.casefold()
        if "then" in text or "recently" in text:
            return RoutingDecision(route="clarify", ambiguities=("date",))
        reports = any(word in text for word in ("headcount", "staff", "active", "salary", "used", "use", "payroll"))
        if reports and "2026" not in text:
            return RoutingDecision(route="clarify", ambiguities=("date",))
        documents = any(word in text for word in ("policy", "allowance", "provide", "allow?", "reimburse", "transport"))
        return RoutingDecision(route="both" if reports and documents else "sql" if reports else "document")


class ScriptedDocuments:
    """Exercise the actual scoped reader with controlled claim selection."""

    def __init__(self, passages: PassageReader) -> None:
        """Inject the real authorized passage reader."""
        self._passages = passages

    async def run(self, scope: TrustedScope, question: str, *, run_id: UUID) -> DocumentAgentResult:
        """Select the relevant page from actual search results without answer keys."""
        evidence = self._passages.search(scope, question, 5)
        text = question.casefold()
        keyword = ("travel" if any(word in text for word in ("travel", "transport", "trips", "reimburse"))
                   else "equipment" if "laptop" in text or "equipment" in text else "annual leave")
        selected = tuple(item for item in evidence if keyword in item.excerpt.casefold())
        return DocumentAgentResult(run_id=run_id, status="candidate" if selected else "insufficient_evidence",
                                   evidence=selected)


class ScriptedReports:
    """Exercise catalog compilation and actual report views without an LLM."""

    def __init__(self, reports: ReportReader) -> None:
        """Inject the real scoped report reader."""
        self._reports = reports
        self.timeout = False
        self.failure_status = "timeout"

    async def run(self, scope: TrustedScope, question: str, *, run_id: UUID) -> SQLAgentResult:
        """Compile a bounded synthetic request from text and return actual view output."""
        if self.timeout:
            return SQLAgentResult(run_id=run_id, status=self.failure_status)
        text = question.casefold()
        if "salary" in text or "payroll" in text:
            return SQLAgentResult(run_id=run_id, status="unsupported")
        month = 7 if "july" in text else 6
        period = Period(start=date(2026, month, 1), end=date(2026, month, 31 if month == 7 else 30))
        filters = (DimensionValue(dimension="department", value="operations"),) if "operations" in text else ()
        metric = "leave_usage" if "used" in text or "use in" in text else "headcount"
        result = self._reports.run(scope, ReportSpec(metric_id=metric, period=period, filters=filters))
        return SQLAgentResult(run_id=run_id, status="candidate" if result.rows else "insufficient_evidence",
                              evidence=(result,) if result.rows else ())


class ScriptedSynthesizer:
    """Select whole source sentences and actual report rows for the production verifier."""

    async def draft(self, question: str, execution: QuestionExecution, *, remaining_seconds: float) -> str:
        """Produce typed selections from run evidence without seeing expected answers."""
        claims = []
        text = question.casefold()
        for item in execution.document_evidence:
            statements = [sentence.strip() for sentence in split(r"(?<=[.!?])\s+", item.excerpt) if sentence.strip()]
            desired = ("Personal holidays" if "personal" in text else "Approved client"
                       if any(word in text for word in ("transport", "trips", "reimburse"))
                       else "Every starter" if "laptop" in text or "equipment" in text else "Employees receive")
            quote = next((sentence for sentence in statements if sentence.startswith(desired)), statements[-1])
            claims.append({"chunk_id": str(item.chunk_id), "quote": quote})
        return dumps({"abstain": False, "document_claims": claims, "report_claims": [
            {"report_index": index, "row_index": row_index, "spec": report.spec.model_dump(mode="json"),
             "unit": report.unit, "row": row.model_dump(mode="json")}
            for index, report in enumerate(execution.report_evidence) for row_index, row in enumerate(report.rows)]})
