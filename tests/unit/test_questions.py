"""DEV-99 routing, isolated concurrent branches, deadlines and permission enforcement."""

import asyncio
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from hr_intelligence_platform.backend.application.ask import QuestionService
from hr_intelligence_platform.backend.domain.document_agent import DocumentAgentResult
from hr_intelligence_platform.backend.domain.errors import PermissionDenied, ProviderUnavailable
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, ReportEvidence
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.metrics import ReportRow, ReportSpec
from hr_intelligence_platform.backend.domain.questions import QuestionCommand, RoutingDecision
from hr_intelligence_platform.backend.domain.sql_agent import SQLAgentResult
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow

SCOPE = TrustedScope(tenant_id=UUID(int=1), principal_id=UUID(int=2),
                     capabilities={"documents:read", "reports:read"})
PASSAGE = DocumentEvidence(document_id=UUID(int=3), document_version_id=UUID(int=4),
    chunk_id=UUID(int=5), page=1, excerpt="Synthetic policy: 20 leave days.")
REPORT = ReportEvidence(spec=ReportSpec(metric_id="headcount",
    period={"start": "2026-01-01", "end": "2026-01-31"}), unit="people",
    rows=(ReportRow(result=6),), observed_at=datetime(2026, 2, 1, tzinfo=timezone.utc))


class Router:
    """Controlled routing decisions, never an external model."""

    def __init__(self, route="both", ambiguities=()):
        self.decision = RoutingDecision(route=route, ambiguities=ambiguities)
        self.calls = []

    async def decide(self, question, *, remaining_seconds):
        self.calls.append((question, remaining_seconds))
        return self.decision


class Audit:
    """Keep only safe security events, with an injectable durable-write failure."""

    def __init__(self):
        self.events = []
        self.failure = None

    def append(self, event):
        if self.failure:
            raise self.failure
        self.events.append(event)


class Branch:
    """Independent synthetic agent with explicit start, release and cleanup signals."""

    def __init__(self, name, status="candidate"):
        self.name, self.status, self.calls = name, status, []
        self.started, self.release = asyncio.Event(), None
        self.closed = False
        self.failure = None
        self.change = lambda result: result

    async def run(self, scope, question, *, run_id):
        self.calls.append((scope, question, run_id))
        self.started.set()
        try:
            if self.release is not None:
                await self.release.wait()
            if self.failure:
                raise self.failure
            evidence = (PASSAGE,) if self.name == "document" else (REPORT,)
            result_type = DocumentAgentResult if self.name == "document" else SQLAgentResult
            return self.change(result_type(run_id=run_id, status=self.status,
                evidence=evidence if self.status == "candidate" else ()))
        finally:
            self.closed = True


def setup(route="both", *, timeout=30):
    router, document, sql, audit = Router(route), Branch("document"), Branch("sql"), Audit()
    service = QuestionService(LangGraphQuestionWorkflow(router, document, sql, audit),
                              timeout_seconds=timeout)
    return service, router, document, sql, audit


@pytest.mark.parametrize("route", ["document", "sql", "both", "clarify"])
def test_all_routes_produce_typed_evidence(route):
    service, router, document, sql, audit = setup(route)
    result = asyncio.run(service.ask(SCOPE, QuestionCommand(question="Synthetic January 2026 question")))
    assert result.route == route
    assert result.status == ("clarification" if route == "clarify" else "complete")
    assert bool(result.document_evidence) == (route in {"document", "both"})
    assert bool(result.report_evidence) == (route in {"sql", "both"})
    for agent in (document, sql):
        assert bool(agent.calls) == (route in {agent.name, "both"})
        if agent.calls:
            assert agent.calls[0][0] == SCOPE and agent.calls[0][2] == result.run_id
    assert all(event.correlation_id == result.run_id for event in audit.events)
    assert "Synthetic January" not in str(audit.events)


@pytest.mark.parametrize("ambiguity", ["date", "entity", "metric"])
@pytest.mark.parametrize("mode", ["auto", "document", "sql", "both"])
def test_ambiguity_blocks_all_agents_including_explicit_modes(ambiguity, mode):
    service, router, document, sql, _ = setup("clarify")
    router.decision = RoutingDecision(route="clarify", ambiguities=(ambiguity,))
    result = asyncio.run(service.ask(SCOPE, QuestionCommand(question="Which people last quarter?", mode=mode)))
    assert result.status == "clarification" and not document.calls and not sql.calls


@pytest.mark.parametrize("mode", ["document", "sql", "both"])
def test_explicit_mode_selects_source_after_ambiguity_check(mode):
    service, router, _, _, _ = setup("document")
    result = asyncio.run(service.ask(SCOPE, QuestionCommand(question="January 2026 headcount", mode=mode)))
    assert result.route == mode and len(router.calls) == 1


@pytest.mark.parametrize("capabilities,mode,selected,router_called", [
    (set(), "auto", "document", False),
    ({"documents:read"}, "sql", "sql", False),
    ({"documents:read"}, "auto", "both", True),
    ({"reports:read"}, "auto", "document", True),
])
def test_denied_sources_never_start(capabilities, mode, selected, router_called):
    service, router, document, sql, audit = setup(selected)
    scope = SCOPE.model_copy(update={"capabilities": frozenset(capabilities)})
    with pytest.raises(PermissionDenied):
        asyncio.run(service.ask(scope, QuestionCommand(question="Synthetic question", mode=mode)))
    assert bool(router.calls) == router_called
    assert not document.calls and not sql.calls
    assert audit.events[-1].outcome == "denied"


@pytest.mark.parametrize("status,reason", [
    ("timeout", "timeout"), ("unavailable", "unavailable"), ("unsupported", "unsupported_metric"),
    ("insufficient_evidence", "insufficient_evidence"), ("denied", "denied"),
    ("limit_exceeded", "limit_exceeded"), ("budget_exceeded", "budget_exceeded"),
    ("invalid_tool", "invalid_tool"),
])
def test_partial_result_preserves_successful_branch(status, reason):
    service, _, _, sql, _ = setup()
    sql.status = status
    result = asyncio.run(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
    assert result.status == "partial" and result.document_evidence == (PASSAGE,)
    assert not result.report_evidence and result.branch_errors[0].reason == reason


def test_late_sql_clarification_discards_other_branch_evidence():
    service, _, _, sql, _ = setup()
    sql.status = "clarification"
    result = asyncio.run(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
    assert result.status == "clarification" and result.route == "clarify"
    assert not result.document_evidence and not result.report_evidence


def test_mixed_tasks_start_concurrently_and_do_not_overwrite():
    async def execute():
        service, _, document, sql, _ = setup()
        document.release, sql.release = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
        async with asyncio.timeout(2):
            await document.started.wait()
            await sql.started.wait()
            sql.release.set()
            document.release.set()
            result = await task
        assert result.document_evidence == (PASSAGE,) and result.report_evidence == (REPORT,)
    asyncio.run(execute())


def test_shared_deadline_preserves_finished_branch_and_cleans_pending_one():
    async def execute():
        service, _, document, sql, _ = setup(timeout=0.2)
        sql.release = asyncio.Event()
        result = await service.ask(SCOPE, QuestionCommand(question="Synthetic question"))
        assert result.status == "partial" and result.document_evidence == (PASSAGE,)
        assert result.branch_errors[0].reason == "timeout"
        assert document.closed and sql.closed
    asyncio.run(execute())


def test_routing_deadline_cancels_provider_and_never_starts_agents():
    async def execute():
        service, router, document, sql, _ = setup(timeout=0.05)
        closed = asyncio.Event()
        async def decide(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        router.decide = decide
        with pytest.raises(ProviderUnavailable):
            await service.ask(SCOPE, QuestionCommand(question="Synthetic"))
        assert closed.is_set() and not document.calls and not sql.calls
    asyncio.run(execute())


def test_caller_cancellation_drains_both_children():
    async def execute():
        service, _, document, sql, _ = setup()
        document.release, sql.release = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
        await document.started.wait()
        await sql.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert document.closed and sql.closed
    asyncio.run(execute())


def test_concurrent_requests_do_not_share_scope_or_run_identity():
    async def execute():
        service, _, document, sql, _ = setup()
        other = SCOPE.model_copy(update={"tenant_id": UUID(int=99)})
        results = await asyncio.gather(*(service.ask(scope, QuestionCommand(question=f"Question {i}"))
                                        for i, scope in enumerate((SCOPE, other))))
        assert results[0].run_id != results[1].run_id
        for agent in (document, sql):
            assert {(call[0].tenant_id, call[2]) for call in agent.calls} == {
                (SCOPE.tenant_id, results[0].run_id), (other.tenant_id, results[1].run_id)}
    asyncio.run(execute())


@pytest.mark.parametrize("mutation", ["run", "conflict", "wrong_type", "failed_evidence", "empty"])
def test_invalid_branch_outputs_fail_closed(mutation):
    service, _, document, _, _ = setup()
    def change(result):
        if mutation == "wrong_type":
            return SQLAgentResult(run_id=result.run_id, status="candidate", evidence=(REPORT,))
        updates = {
            "run": {"run_id": uuid4()},
            "conflict": {"evidence": (PASSAGE, PASSAGE.model_copy(update={"excerpt": "forged"}))},
            "failed_evidence": {"status": "unavailable"}, "empty": {"evidence": ()},
        }
        return result.model_copy(update=updates[mutation])
    document.change = change
    result = asyncio.run(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
    assert result.status == "partial" and not result.document_evidence
    assert result.report_evidence == (REPORT,) and result.branch_errors[0].reason == "unavailable"


def test_duplicate_evidence_merges_by_identity():
    service, _, document, sql, _ = setup()
    document.change = lambda result: result.model_copy(update={"evidence": (PASSAGE, PASSAGE)})
    sql.change = lambda result: result.model_copy(update={"evidence": (REPORT, REPORT)})
    result = asyncio.run(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
    assert result.document_evidence == (PASSAGE,) and result.report_evidence == (REPORT,)


@pytest.mark.parametrize("text", ["", " ", "x" * 8193, "字" * 3000, "bad\x00text", "\ud800"])
def test_invalid_input_rejected_before_model_or_agent(text):
    service, router, document, sql, _ = setup()
    with pytest.raises(ValueError):
        asyncio.run(service.ask(SCOPE, QuestionCommand.model_construct(question=text, mode="auto")))
    assert not router.calls and not document.calls and not sql.calls


def test_scope_is_required_and_command_cannot_carry_identity():
    service, router, _, _, _ = setup()
    with pytest.raises(ValueError):
        asyncio.run(service.ask(None, QuestionCommand(question="Synthetic")))
    with pytest.raises(ValidationError):
        QuestionCommand(question="Synthetic", tenant_id=UUID(int=9))
    assert not router.calls


def test_audit_failure_is_safe_and_starts_no_model_or_agent(caplog):
    service, router, document, sql, audit = setup()
    audit.failure = RuntimeError("synthetic-secret private-HR")
    with pytest.raises(ProviderUnavailable) as error:
        asyncio.run(service.ask(SCOPE, QuestionCommand(question="private-HR")))
    assert "synthetic-secret" not in str(error.value) + caplog.text
    assert "private-HR" not in str(error.value) + caplog.text
    assert not router.calls and not document.calls and not sql.calls


def test_all_failed_sources_abstain_without_prose_or_evidence(caplog):
    service, _, document, sql, _ = setup()
    document.failure = sql.failure = RuntimeError("private-HR synthetic-secret")
    result = asyncio.run(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
    assert result.status == "insufficient_evidence" and len(result.branch_errors) == 2
    assert "private-HR" not in result.model_dump_json() + caplog.text


@pytest.mark.parametrize("seconds", [0, -1, 31, float("nan"), float("inf")])
def test_invalid_deadline_configuration(seconds):
    with pytest.raises(ValueError):
        setup(timeout=seconds)
