"""Service boundary tests: access refresh, deadlines, cancellation and safe errors."""

import asyncio
from json import dumps
from uuid import UUID

import pytest

from hr_intelligence_platform.backend.application.cited_answers import CitedQuestionService
from hr_intelligence_platform.backend.domain.errors import InaccessibleObject, PermissionDenied
from hr_intelligence_platform.backend.domain.questions import QuestionCommand
from hr_intelligence_platform.backend.domain.metrics import ReportRow
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow
from tests.unit.test_question_verification import draft
from tests.unit.test_questions import Audit, Branch, PASSAGE, REPORT, Router, SCOPE


class Synthesizer:
    """Controlled draft with optional revocation or failure during generation."""

    def __init__(self):
        self.calls = []
        self.change = lambda: None
        self.failure = None

    async def draft(self, question, execution, *, remaining_seconds):
        self.calls.append((question, execution, remaining_seconds))
        self.change()
        if self.failure:
            raise self.failure
        return dumps(draft())


class Passages:
    """Scoped synthetic reader with per-read visibility checks."""

    def __init__(self):
        self.allowed, self.calls, self.changed = True, [], False

    def page(self, scope, ref):
        self.calls.append((scope, ref))
        if scope != SCOPE or not self.allowed:
            raise InaccessibleObject()
        return (PASSAGE.model_copy(update={"excerpt": "Changed."}) if self.changed else PASSAGE,)


class Reports:
    """Report port with revocation and changed-result controls."""

    def __init__(self):
        self.allowed, self.calls = True, []
        self.result = REPORT

    def run(self, scope, spec):
        self.calls.append((scope, spec))
        if scope != SCOPE or not self.allowed:
            raise PermissionDenied()
        return self.result


def setup(route="both", timeout=30):
    document, sql, audit = Branch("document"), Branch("sql"), Audit()
    synth, passages, reports = Synthesizer(), Passages(), Reports()
    service = CitedQuestionService(LangGraphQuestionWorkflow(Router(route), document, sql, audit),
        synth, passages, reports, timeout_seconds=timeout)
    return service, synth, passages, reports, document, sql


def ask(service, scope=SCOPE):
    return asyncio.run(service.ask(scope, QuestionCommand(question="Synthetic January 2026 question")))


@pytest.mark.parametrize("route", ["document", "sql", "both", "clarify"])
def test_service_publishes_verified_outcomes_with_scoped_refresh(route):
    service, synth, passages, reports, _, _ = setup(route)
    result = ask(service)
    assert result.status == ("clarification" if route == "clarify" else "complete")
    assert bool(synth.calls) == (route != "clarify")
    assert bool(passages.calls) == (route in {"document", "both"})
    assert bool(reports.calls) == (route in {"sql", "both"})


@pytest.mark.parametrize("change", ["document_revoked", "report_revoked", "both_revoked",
    "document_changed", "report_changed", "unit_changed", "spec_changed", "membership_revoked"])
def test_change_during_synthesis_cannot_escape_final_recheck(change):
    service, synth, passages, reports, _, _ = setup()
    def mutate():
        if change in {"document_revoked", "both_revoked", "membership_revoked"}:
            passages.allowed = False
        if change in {"report_revoked", "both_revoked", "membership_revoked"}:
            reports.allowed = False
        if change == "document_changed":
            passages.changed = True
        updates = {"report_changed": {"rows": (ReportRow(result=999),)},
            "unit_changed": {"unit": "days"},
            "spec_changed": {"spec": REPORT.spec.model_copy(update={"metric_id": "leave_usage"})}}
        if change in updates:
            reports.result = REPORT.model_copy(update=updates[change])
    synth.change = mutate
    result = ask(service)
    assert result.status == ("insufficient_evidence" if change in {"both_revoked", "membership_revoked"} else "partial")
    assert "999" not in result.answer
    if change in {"document_revoked", "document_changed"}:
        assert not result.document_evidence and result.report_evidence
    elif change not in {"both_revoked", "membership_revoked"}:
        assert result.document_evidence and not result.report_evidence


@pytest.mark.parametrize("scope", [SCOPE.model_copy(update={"tenant_id": UUID(int=99)}),
                                   SCOPE.model_copy(update={"principal_id": UUID(int=99)})])
def test_cross_tenant_or_wrong_principal_evidence_is_discarded(scope):
    service, _, _, _, _, _ = setup()
    result = ask(service, scope)
    assert result.status == "insufficient_evidence"
    assert not result.document_evidence and not result.report_evidence


def test_synthesis_failure_abstains_and_hides_provider_details(caplog):
    service, synth, passages, reports, _, _ = setup()
    synth.failure = RuntimeError("synthetic-secret private-HR")
    result = ask(service)
    assert result.status == "insufficient_evidence" and passages.calls and reports.calls
    assert "synthetic-secret" not in result.model_dump_json() + caplog.text
    assert "private-HR" not in result.model_dump_json() + caplog.text


def test_unavailable_branch_yields_labeled_partial_answer():
    service, _, _, _, _, sql = setup()
    sql.status = "unavailable"
    result = ask(service)
    assert result.status == "partial" and "Report source unavailable (unavailable)" in result.answer


def test_branch_timeout_reserves_time_for_final_partial_answer():
    service, synth, _, _, _, sql = setup(timeout=0.3)
    sql.release = asyncio.Event()
    result = ask(service)
    assert result.status == "partial" and result.branch_errors[0].reason == "timeout"
    assert synth.calls and sql.closed


def test_synthesis_timeout_cancels_provider_and_abstains():
    service, synth, _, _, _, _ = setup(timeout=0.15)
    closed = []
    async def hang(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    synth.draft = hang
    assert ask(service).status == "insufficient_evidence" and closed


def test_caller_cancellation_during_synthesis_propagates():
    async def run():
        service, synth, _, _, _, _ = setup()
        started, closed = asyncio.Event(), asyncio.Event()
        async def hang(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        synth.draft = hang
        task = asyncio.create_task(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
    asyncio.run(run())


@pytest.mark.parametrize("seconds", [0, -1, 31, float("nan"), float("inf")])
def test_invalid_total_budget_is_rejected(seconds):
    with pytest.raises(ValueError):
        setup(timeout=seconds)


@pytest.mark.parametrize("kind", ["scope", "command", "identity", "permissions"])
def test_invalid_request_never_reaches_synthesis(kind):
    service, synth, _, _, _, _ = setup()
    scope = None if kind == "scope" else SCOPE
    if kind == "permissions":
        scope = SCOPE.model_copy(update={"capabilities": frozenset()})
    command = (QuestionCommand.model_construct(question="bad\x00text", mode="auto")
               if kind == "command" else QuestionCommand(question="Synthetic"))
    with pytest.raises((ValueError, PermissionDenied)):
        asyncio.run(service.ask(scope, command, run_id="bad" if kind == "identity" else None))
    assert not synth.calls


def test_pre_synthesis_refresh_never_sends_denied_evidence_to_the_model():
    service, synth, passages, reports, _, _ = setup()
    passages.allowed = reports.allowed = False
    result = ask(service)
    assert result.status == "insufficient_evidence" and not synth.calls


def test_refresh_timeout_keeps_the_other_source_and_labels_the_failure():
    service, _, passages, _, _, _ = setup()
    def timeout(*args):
        raise TimeoutError()
    passages.page = timeout
    result = ask(service)
    assert result.status == "partial" and result.report_evidence
    assert not result.document_evidence and result.branch_errors[0].reason == "timeout"


def test_new_observation_time_is_preserved_when_report_values_are_unchanged():
    from datetime import timedelta
    service, _, _, reports, _, _ = setup()
    reports.result = REPORT.model_copy(update={"observed_at": REPORT.observed_at + timedelta(seconds=1)})
    result = ask(service)
    assert result.status == "complete" and result.report_evidence == (reports.result,)
    assert reports.result.observed_at.isoformat() in result.answer


def test_cancellation_during_access_refresh_drains_the_synchronous_reader():
    from threading import Event
    async def run():
        service, synth, passages, _, _, _ = setup()
        started, released = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()
        closed = Event()
        def page(*args):
            loop.call_soon_threadsafe(started.set)
            try:
                assert released.wait(2)
                return (PASSAGE,)
            finally:
                closed.set()
        passages.page = page
        task = asyncio.create_task(service.ask(SCOPE, QuestionCommand(question="Synthetic question")))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set() and not synth.calls
    asyncio.run(run())


def test_untrusted_adapter_value_does_not_emit_serializer_diagnostics(recwarn, caplog):
    service, _, _, reports, _, _ = setup()
    # Deliberately bypass the type contract to exercise a hostile adapter boundary.
    reports.result = REPORT.model_copy(update={"rows": ({"result": "private-HR synthetic-secret"},)})
    result = ask(service)
    assert result.status == "partial" and not result.report_evidence
    diagnostics = caplog.text + " ".join(str(w.message) for w in recwarn)
    assert "synthetic-secret" not in diagnostics + result.model_dump_json()
    assert "private-HR" not in diagnostics + result.model_dump_json()


@pytest.mark.parametrize("seconds", [-1, 0.15, 60])
def test_caller_deadline_is_shared_and_cannot_extend_service_budget(seconds):
    async def scenario():
        service, *_ = setup(timeout=0.3)
        deadlines = []
        original = service._workflow.run

        async def record(*args, **kwargs):
            deadlines.append(kwargs["deadline"])
            return await original(*args, **kwargs)

        service._workflow.run = record
        before = asyncio.get_running_loop().time()
        command = QuestionCommand(question="Synthetic January 2026 question")
        if seconds < 0:
            with pytest.raises(TimeoutError):
                await service.ask(SCOPE, command, deadline=before + seconds)
            assert not deadlines
        else:
            await service.ask(SCOPE, command, deadline=before + seconds)
            assert before < deadlines[0] <= before + min(seconds, 0.3)
    asyncio.run(scenario())


@pytest.mark.parametrize("deadline", [float("inf"), float("nan")])
def test_nonfinite_caller_deadline_is_rejected(deadline):
    service, *_ = setup()
    with pytest.raises(ValueError, match="deadline"):
        asyncio.run(service.ask(SCOPE, QuestionCommand(question="Synthetic?"), deadline=deadline))
