"""Finalize question evidence under one deadline using injected synthesis/read ports."""

import asyncio
from math import isfinite
from uuid import UUID, uuid4

from .blocking import run_blocking
from .citations import CitationService
from .ports import AnswerSynthesizer, PassageReader, QuestionWorkflow, ReportReader
from .question_verification import verify_question_answer
from ..domain.errors import InaccessibleObject, PermissionDenied
from ..domain.evidence import PageRef, ReportEvidence
from ..domain.identity import TrustedScope
from ..domain.questions import ExecutionError, QuestionCommand, QuestionExecution, QuestionOutcome


class CitedQuestionService:
    """Compose evidence execution, one model draft, access refresh and verification."""

    def __init__(self, workflow: QuestionWorkflow, synthesizer: AnswerSynthesizer,
                 passages: PassageReader, reports: ReportReader, *,
                 timeout_seconds: float = 30.0) -> None:
        """Inject scoped collaborators and a finite total budget of at most 30 seconds."""
        if not isfinite(timeout_seconds) or not 0 < timeout_seconds <= 30:
            raise ValueError("Question deadline must be within 30 seconds")
        self._workflow, self._synthesizer = workflow, synthesizer
        self._passages, self._reports, self._timeout = passages, reports, timeout_seconds

    async def ask(self, scope: TrustedScope, command: QuestionCommand, *,
                  run_id: UUID | None = None, deadline: float | None = None) -> QuestionOutcome:
        """Return checked citations/numbers; deny invalid identity and propagate cancellation.

        Routing/authorization errors retain their existing safe failure contracts.
        Synthesis failure abstains. Refresh failure removes the affected source.
        Bounded synchronous I/O drains before cancellation returns its resources.
        An optional monotonic caller deadline can shorten, never extend, the
        configured budget. An expired deadline raises TimeoutError before work.
        """
        if not isinstance(scope, TrustedScope) or not isinstance(command, QuestionCommand):
            raise ValueError("Verified scope and question command are required")
        scope = TrustedScope.model_validate(scope.model_dump(warnings=False))
        command = QuestionCommand.model_validate(command.model_dump(warnings=False))
        if run_id is not None and not isinstance(run_id, UUID):
            raise ValueError("Invalid question run identity")
        run_id = run_id or uuid4()
        loop = asyncio.get_running_loop()
        if deadline is not None and (not isfinite(deadline)):
            raise ValueError("Invalid question deadline")
        local_deadline = loop.time() + self._timeout
        deadline = min(deadline, local_deadline) if deadline is not None else local_deadline
        if deadline <= loop.time():
            raise TimeoutError()
        reserve = min(5.0, (deadline - loop.time()) / 3)
        execution = await self._workflow.run(scope, command, run_id=run_id, deadline=deadline - reserve)
        execution = QuestionExecution.model_validate(execution.model_dump(warnings=False))
        if execution.run_id != run_id:
            raise ValueError("Wrong question run identity")
        if execution.status in {"clarification", "insufficient_evidence"}:
            return verify_question_answer("", execution)
        # A fast branch may have finished while its sibling was still running.
        # Refresh before sending any retained source text to the final model.
        execution = await self._refresh(scope, execution, deadline)
        if execution.status == "insufficient_evidence":
            return verify_question_answer("", execution)
        raw = ""
        # Leave half of the remaining budget for fresh authorization and data reads.
        remaining = max(0.0, deadline - loop.time()) / 2
        if remaining:
            try:
                async with asyncio.timeout(remaining):
                    raw = await self._synthesizer.draft(command.question, execution,
                                                       remaining_seconds=remaining)
            except Exception:
                # Provider errors can contain HR content or credentials.
                raw = ""
        candidate = verify_question_answer(raw, execution)
        if candidate.status == "insufficient_evidence":
            return candidate
        refreshed = await self._refresh(scope, execution, deadline)
        return verify_question_answer(raw, refreshed)

    async def _refresh(self, scope: TrustedScope, execution: QuestionExecution,
                       deadline: float) -> QuestionExecution:
        async def documents():
            try:
                async with asyncio.timeout_at(deadline):
                    pages = {}
                    for item in execution.document_evidence:
                        key = (item.document_id, item.document_version_id, item.page)
                        if key not in pages:
                            ref = PageRef(document_id=item.document_id,
                                document_version_id=item.document_version_id, page=item.page)
                            pages[key] = await run_blocking(CitationService(self._passages).page, scope, ref)
                        if item not in pages[key]:
                            raise InaccessibleObject()
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError()
                    return execution.document_evidence, None
            except TimeoutError:
                return (), "timeout"
            except (InaccessibleObject, PermissionDenied):
                return (), "insufficient_evidence"
            except Exception:
                return (), "unavailable"

        async def reports():
            try:
                async with asyncio.timeout_at(deadline):
                    refreshed = []
                    for previous in execution.report_evidence:
                        current = await run_blocking(self._reports.run, scope, previous.spec)
                        current = ReportEvidence.model_validate(current.model_dump(warnings=False))
                        if (current.spec != previous.spec or current.rows != previous.rows
                                or current.unit != previous.unit
                                or current.catalog_version != previous.catalog_version):
                            raise InaccessibleObject()
                        refreshed.append(current)
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError()
                    return tuple(refreshed), None
            except TimeoutError:
                return (), "timeout"
            except (InaccessibleObject, PermissionDenied):
                return (), "insufficient_evidence"
            except Exception:
                return (), "unavailable"

        # TaskGroup propagates caller cancellation while draining both readers.
        async with asyncio.TaskGroup() as group:
            document_task = group.create_task(documents()) if execution.document_evidence else None
            report_task = group.create_task(reports()) if execution.report_evidence else None
        documents_result, doc_error = document_task.result() if document_task else ((), None)
        reports_result, sql_error = report_task.result() if report_task else ((), None)
        errors = list(execution.branch_errors)
        for branch, reason in (("document", doc_error), ("sql", sql_error)):
            if reason:
                errors.append(ExecutionError(branch=branch, reason=reason))
        sources = bool(documents_result) + bool(reports_result)
        expected = 2 if execution.route == "both" else 1
        return QuestionExecution(run_id=execution.run_id, route=execution.route,
            status="complete" if sources == expected else "partial" if sources else "insufficient_evidence",
            document_evidence=documents_result, report_evidence=reports_result, branch_errors=tuple(errors))
