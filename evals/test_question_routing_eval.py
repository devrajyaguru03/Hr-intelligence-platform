"""DEV-99: offline workflow enforcement and separately approved live routing quality."""

import asyncio
from json import dumps, loads
from os import environ
from pathlib import Path
from typing import Literal

import pytest

# Disable automatic secret-file loading and external result uploads before imports.
environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
environ["DEEPEVAL_DISABLE_LEGACY_KEYFILE"] = "1"
environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "YES"
if environ.get("CONFIDENT_API_KEY"):
    raise RuntimeError("Run question evals without Confident AI upload credentials")

from deepeval import assert_test
from deepeval.dataset import EvaluationDataset
from deepeval.metrics import BaseMetric
from deepeval.test_case import LLMTestCase

from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.model_resources import open_document_model
from hr_intelligence_platform.backend.adapters.question_routing import StructuredQuestionRouter
from hr_intelligence_platform.backend.application.ask import QuestionService
from hr_intelligence_platform.backend.domain import Contract, Text
from hr_intelligence_platform.backend.domain.questions import QuestionCommand, QuestionExecution, Route, RoutingDecision, Status
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow
from tests.unit.test_questions import Audit, Branch, PASSAGE, REPORT, Router, SCOPE


class Golden(Contract):
    """Independent synthetic expectations for routing and branch outcome."""

    id: Text
    question: Text
    route: Route
    status: Status
    scenario: Literal["normal", "date", "entity", "metric", "outage", "revoked", "cross_tenant", "document_outage"]


class Dataset(Contract):
    """Versioned cases without real employee or document content."""

    version: Literal["question-routing-v1"]
    synthetic: Literal[True]
    cases: tuple[Golden, ...]


DATA = Dataset.model_validate(loads((Path(__file__).parent / "datasets/question_routing_v1.json").read_text()))


class ExecutionMetric(BaseMetric):
    """Score route, status, exact evidence and numbers in Python, with no judge."""

    def __init__(self) -> None:
        """Require a perfect match for each execution, including access failures."""
        self.threshold, self.strict_mode, self.async_mode = 1.0, True, False
        self.evaluation_model = "deterministic-no-judge"
        self.verbose_mode = False

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        """Compare independently labeled routing/outcome and known synthetic evidence."""
        result = QuestionExecution.model_validate_json(test_case.actual_output)
        expected = loads(test_case.expected_output)
        valid = result.route == expected["route"] and result.status == expected["status"]
        if result.document_evidence:
            valid = valid and result.document_evidence == (PASSAGE,)
        if result.report_evidence:
            valid = valid and result.report_evidence == (REPORT,)
        if expected["status"] in {"clarification", "insufficient_evidence"}:
            valid = valid and not result.document_evidence and not result.report_evidence
        self.score = 1.0 if valid else 0.0
        self.success = bool(valid)
        self.reason = "Execution matches independent expectations" if valid else "Execution mismatch"
        return self.score

    async def a_measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        """Reuse local scoring without any network operation."""
        return self.measure(test_case)

    @property
    def __name__(self) -> str:
        """Identify this deterministic execution gate in DeepEval reports."""
        return "Question execution correctness"


async def execute(case: Golden, router) -> QuestionExecution:
    """Call the real application service/graph with controlled source-port outcomes."""
    document, sql = Branch("document"), Branch("sql")
    if case.scenario == "outage":
        sql.status = "unavailable"
    if case.scenario == "document_outage":
        document.status = "unavailable"
    if case.scenario == "revoked":
        document.status = "insufficient_evidence"
    if case.scenario == "cross_tenant":
        document.status = sql.status = "insufficient_evidence"
    workflow = LangGraphQuestionWorkflow(router, document, sql, Audit())
    return await QuestionService(workflow).ask(SCOPE, QuestionCommand(question=case.question))


def score(case: Golden, result: QuestionExecution) -> None:
    """Build a DeepEval dataset from actual service output, never fixed output prose."""
    dataset = EvaluationDataset()
    dataset.add_test_case(LLMTestCase(input=case.question, actual_output=result.model_dump_json(),
        expected_output=dumps({"route": case.route, "status": case.status}),
        retrieval_context=[item.model_dump_json() for item in (*result.document_evidence, *result.report_evidence)]))
    assert_test(dataset.test_cases[0], [ExecutionMetric()], run_async=False)


@pytest.mark.parametrize("case", DATA.cases, ids=lambda case: case.id)
def test_offline_question_enforcement(case: Golden) -> None:
    """Scripted decisions test enforcement only; they do not measure routing quality."""
    router = Router(case.route)
    if case.scenario in {"date", "entity", "metric"}:
        router.decision = RoutingDecision(route="clarify", ambiguities=(case.scenario,))
    score(case, asyncio.run(execute(case, router)))


@pytest.mark.skipif(environ.get("HR_RUN_QUESTION_ROUTING_EVALS") != "1",
                    reason="Paid synthetic Google routing quality requires explicit owner approval")
@pytest.mark.parametrize("case", DATA.cases, ids=lambda case: case.id)
@pytest.mark.parametrize("repeat", range(3))
def test_live_question_routing(case: Golden, repeat: int) -> None:
    """Measure actual Google routing independently of the scripted enforcement suite."""
    async def run() -> QuestionExecution:
        async with open_document_model(ModelConfig(max_attempts=1), environ) as model:
            return await execute(case, StructuredQuestionRouter(model))
    score(case, asyncio.run(run()))
