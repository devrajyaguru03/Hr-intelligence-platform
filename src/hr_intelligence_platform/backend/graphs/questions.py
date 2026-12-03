"""Request-local routing graph with independently owned concurrent source tasks."""

import asyncio
from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langchain_core.callbacks import BaseCallbackHandler
from langsmith import tracing_context

from ..application.ask import authorize_question
from ..application.blocking import cancel_and_drain
from ..application.ports import DocumentBranch, QuestionRouter, SecurityAudit, SQLBranch
from ..domain.document_agent import DocumentAgentResult
from ..domain.errors import PermissionDenied, ProviderUnavailable
from ..domain.evidence import DocumentEvidence, ReportEvidence
from ..domain.identity import TrustedScope
from ..domain.questions import (
    Branch, ExecutionError, QuestionCommand, QuestionExecution, Route, RoutingDecision,
)
from ..domain.sql_agent import SQLAgentResult

type BranchResult = DocumentAgentResult | SQLAgentResult


class QuestionState(TypedDict, total=False):
    """Run-local values only: dependencies and verified scope stay outside state."""

    run_id: UUID
    question: str
    route: Route
    document: DocumentAgentResult
    sql: SQLAgentResult
    execution: QuestionExecution


def _document_evidence(result: DocumentAgentResult) -> tuple[DocumentEvidence, ...]:
    items: dict[UUID, DocumentEvidence] = {}
    for item in result.evidence:
        if item.chunk_id in items and items[item.chunk_id] != item:
            raise ValueError("Conflicting document evidence")
        items[item.chunk_id] = item
    return tuple(items.values())


def _report_evidence(result: SQLAgentResult) -> tuple[ReportEvidence, ...]:
    items: dict[str, ReportEvidence] = {}
    for item in result.evidence:
        key = item.spec.model_dump_json()
        if key in items and (items[key].rows != item.rows or items[key].unit != item.unit):
            raise ValueError("Conflicting report evidence")
        items[key] = item
    return tuple(items.values())


async def _run_branch(branch: Branch, agent: DocumentBranch | SQLBranch, scope: TrustedScope,
                      question: str, run_id: UUID, deadline: float) -> BranchResult:
    try:
        result = await agent.run(scope, question, run_id=run_id)
        expected = DocumentAgentResult if branch == "document" else SQLAgentResult
        if not isinstance(result, expected):
            raise ValueError("Wrong branch result")
        result = expected.model_validate(result.model_dump())
        if result.run_id != run_id:
            raise ValueError("Wrong run result")
        if result.status == "candidate":
            evidence = (_document_evidence(result) if isinstance(result, DocumentAgentResult)
                        else _report_evidence(result))
            if not evidence:
                raise ValueError("Missing candidate evidence")
            result = result.model_copy(update={"evidence": evidence})
        elif result.evidence:
            raise ValueError("Failed branch supplied evidence")
        if asyncio.get_running_loop().time() >= deadline:
            return (DocumentAgentResult(run_id=run_id, status="timeout") if branch == "document"
                    else SQLAgentResult(run_id=run_id, status="timeout"))
        return result
    except PermissionDenied:
        if branch == "sql":
            return SQLAgentResult(run_id=run_id, status="denied")
        return DocumentAgentResult(run_id=run_id, status="unavailable")
    except Exception:
        # Adapter/SDK failures can contain HR text or credentials. Never retain them.
        return (DocumentAgentResult(run_id=run_id, status="unavailable") if branch == "document"
                else SQLAgentResult(run_id=run_id, status="unavailable"))


def _merge(state: QuestionState) -> QuestionExecution:
    results = [(branch, state[branch]) for branch in ("document", "sql") if branch in state]
    if any(result.status == "clarification" for _, result in results):
        return QuestionExecution(run_id=state["run_id"], route="clarify", status="clarification",
            clarification="Please specify the dates, entities and metric you mean.")
    documents, reports, errors = (), (), []
    for branch, result in results:
        if result.status == "candidate":
            if branch == "document":
                documents = result.evidence
            else:
                reports = result.evidence
        else:
            reason = "unsupported_metric" if result.status == "unsupported" else result.status
            errors.append(ExecutionError(branch=branch, reason=reason))
    sources = bool(documents) + bool(reports)
    status = "complete" if sources == len(results) else "partial" if sources else "insufficient_evidence"
    return QuestionExecution(run_id=state["run_id"], route=state["route"], status=status,
        document_evidence=documents, report_evidence=reports, branch_errors=tuple(errors))


class LangGraphQuestionWorkflow:
    """Compose one typed graph per call; no shared state, checkpoint or raw traces."""

    def __init__(self, router: QuestionRouter, document: DocumentBranch, sql: SQLBranch,
                 audit: SecurityAudit, *, callbacks: tuple[BaseCallbackHandler, ...] = ()) -> None:
        """Inject narrow capabilities; agents retain their existing tool allowlists."""
        self._router, self._document, self._sql, self._audit = router, document, sql, audit
        self._callbacks = callbacks

    async def run(self, scope: TrustedScope, command: QuestionCommand, *, run_id: UUID,
                  deadline: float) -> QuestionExecution:
        """Route and execute before the shared deadline; drain cancellation cleanup.

        Raise PermissionDenied on denied capabilities and ProviderUnavailable on
        routing/audit failure. Caller cancellation propagates after child cleanup.
        The caller must supply validated scope/command and a monotonic deadline.
        """
        loop = asyncio.get_running_loop()

        async def route(state: QuestionState) -> dict:
            try:
                async with asyncio.timeout_at(deadline):
                    # Explicit modes are checked before model use. Auto requires
                    # at least one source capability, then checks the chosen route.
                    await authorize_question(self._audit, scope,
                        "clarify" if command.mode == "auto" else command.mode, run_id)
                    decision = await self._router.decide(command.question,
                        remaining_seconds=max(0.0, deadline - loop.time()))
                    decision = RoutingDecision.model_validate(decision.model_dump())
                    selected = (decision.route if command.mode == "auto" or decision.route == "clarify"
                                else command.mode)
                    await authorize_question(self._audit, scope, selected, run_id)
                    return {"route": selected}
            except PermissionDenied:
                raise
            except Exception:
                raise ProviderUnavailable("Question routing unavailable") from None

        async def execute(state: QuestionState) -> dict:
            branches = ("document", "sql") if state["route"] == "both" else (state["route"],)
            agents = {"document": self._document, "sql": self._sql}
            tasks: dict[Branch, asyncio.Task[BranchResult]] = {}
            try:
                if loop.time() < deadline:
                    tasks = {branch: asyncio.create_task(_run_branch(branch, agents[branch], scope,
                        command.question, run_id, deadline)) for branch in branches}
                    done, _ = await asyncio.wait(tasks.values(), timeout=max(0.0, deadline - loop.time()))
                else:
                    done = set()
                # Snapshot only work completed before the cutoff. Cleanup cannot
                # turn a late result into successful evidence after the deadline.
                output = {}
                for branch in branches:
                    if branch in tasks and tasks[branch] in done:
                        output[branch] = tasks[branch].result()
                    else:
                        output[branch] = (DocumentAgentResult(run_id=run_id, status="timeout")
                            if branch == "document" else SQLAgentResult(run_id=run_id, status="timeout"))
                return output
            finally:
                await cancel_and_drain(tasks.values())

        async def clarify(state: QuestionState) -> dict:
            return {"execution": QuestionExecution(run_id=run_id, route="clarify", status="clarification",
                clarification="Please specify the dates, entities and metric you mean.")}

        async def merge(state: QuestionState) -> dict:
            return {"execution": _merge(state)}

        graph = StateGraph(QuestionState)
        for name, node in (("route", route), ("execute", execute), ("clarify", clarify), ("merge", merge)):
            graph.add_node(name, node)
        graph.add_edge(START, "route")
        graph.add_conditional_edges("route", lambda state: "clarify" if state["route"] == "clarify"
                                    else "execute", ["clarify", "execute"])
        graph.add_edge("execute", "merge")
        graph.add_edge("merge", END)
        graph.add_edge("clarify", END)
        with tracing_context(enabled=False):
            result = await graph.compile(checkpointer=False).ainvoke(
                {"run_id": run_id, "question": command.question},
                config={"callbacks": list(self._callbacks), "recursion_limit": 8,
                        "run_name": "question-workflow"})
        return result["execution"]
