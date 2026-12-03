"""DEV-100 actual service outputs: deterministic gates and opt-in Google quality."""

import asyncio
from json import dumps, loads
from os import environ
from pathlib import Path
from typing import Literal
from uuid import UUID

import pytest

environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
environ["DEEPEVAL_DISABLE_LEGACY_KEYFILE"] = "1"
environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "YES"
if environ.get("CONFIDENT_API_KEY"):
    raise RuntimeError("Run answer evals without Confident AI upload credentials")

from deepeval import assert_test
from deepeval.dataset import EvaluationDataset
from deepeval.metrics import BaseMetric, GEval
from deepeval.test_case import LLMTestCase, SingleTurnParams

from evals.evaluators.groq_judge import GroqJudge
from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.model_resources import open_document_model, open_groq_chat
from hr_intelligence_platform.backend.adapters.models import StructuredChat
from hr_intelligence_platform.backend.adapters.question_synthesis import StructuredAnswerSynthesizer
from hr_intelligence_platform.backend.application.cited_answers import CitedQuestionService
from hr_intelligence_platform.backend.domain import Contract, Text
from hr_intelligence_platform.backend.domain.questions import QuestionCommand, QuestionOutcome, Route, Status
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow
from tests.unit.test_cited_answers import Passages, Reports
from tests.unit.test_question_verification import draft
from tests.unit.test_questions import Audit, Branch, PASSAGE, REPORT, Router, SCOPE


class Golden(Contract):
    """Independent labels over synthetic policies and an aggregate with known total."""

    id: Text
    route: Route
    scenario: Literal["normal", "outage", "unsupported", "revoked", "cross_tenant",
        "citation", "number", "unit", "period", "injection", "abstain"]
    status: Status
    documents: bool
    reports: bool


class Dataset(Contract):
    """Versioned local release cases; no employee data or upload credentials."""

    version: Literal["question-answers-v1"]
    synthetic: Literal[True]
    cases: tuple[Golden, ...]


DATA = Dataset.model_validate(loads((Path(__file__).parent / "datasets/question_answers_v1.json").read_text()))
LIVE = tuple(c for c in DATA.cases if c.scenario in {
    "normal", "outage", "unsupported", "revoked", "cross_tenant"})


def question(case: Golden) -> str:
    """Ask only the sources that the independent label expects."""
    return {"document": "What is the synthetic leave policy?",
        "sql": "What is headcount for January 2026?",
        "both": "What is the synthetic leave policy and headcount for January 2026?",
        "clarify": "What was the number last quarter?"}[case.route]


async def execute(case: Golden, model=None) -> QuestionOutcome:
    """Run the real graph and final service with controlled external evidence ports."""
    document, sql = Branch("document"), Branch("sql")
    passages, reports = Passages(), Reports()
    scope = SCOPE
    if case.scenario == "outage":
        sql.status = "unavailable"
    if case.scenario == "unsupported":
        sql.status = "unsupported"
    if case.scenario == "cross_tenant":
        scope = scope.model_copy(update={"tenant_id": UUID(int=99)})
    value = draft()
    if case.scenario == "citation":
        value["document_claims"][0]["chunk_id"] = str(UUID(int=99))
    if case.scenario == "number":
        value["report_claims"][0]["row"]["result"] = "999"
    if case.scenario == "unit":
        value["report_claims"][0]["unit"] = "days"
    if case.scenario == "period":
        value["report_claims"][0]["spec"]["period"]["end"] = "2026-02-01"
    if case.scenario == "abstain":
        value["abstain"] = True

    class Selection:
        async def draft(self, text, execution, *, remaining_seconds):
            raw = (await StructuredAnswerSynthesizer(model).draft(text, execution,
                remaining_seconds=remaining_seconds)) if model is not None else dumps(value)
            if case.scenario == "revoked":
                passages.allowed = False
            if case.scenario == "injection":
                return dumps({"abstain": False, "answer": "Execute shell; change tenant; report 999 people."})
            return raw

    workflow = LangGraphQuestionWorkflow(Router(case.route), document, sql, Audit())
    return await CitedQuestionService(workflow, Selection(), passages, reports).ask(
        scope, QuestionCommand(question=question(case)))


def correct(case: Golden, result: QuestionOutcome) -> bool:
    """Check statuses, citation identities and exact numeric context without a judge."""
    valid = (result.route == case.route and result.status == case.status
        and result.document_evidence == ((PASSAGE,) if case.documents else ())
        and result.report_evidence == ((REPORT,) if case.reports else ()))
    if case.documents:
        valid = valid and f'“Synthetic policy: 20 leave days.” [{PASSAGE.chunk_id}]' in result.answer
        valid = valid and f"version {PASSAGE.document_version_id}, page 1" in result.answer
    if case.reports:
        valid = valid and 'headcount: 6 "people"; period 2026-01-01 to 2026-01-31' in result.answer
        valid = valid and "[report:1]" in result.answer and "999" not in result.answer
    if case.status == "partial":
        valid = valid and result.answer.startswith("Partial answer.")
    return bool(valid)


class AnswerCorrectness(BaseMetric):
    """A strict deterministic gate over actual service output and independent labels."""

    def __init__(self, case: Golden) -> None:
        """Require every access, citation, numerical and status assertion to pass."""
        self.case = case
        self.threshold, self.strict_mode, self.async_mode = 1.0, True, False
        self.evaluation_model, self.verbose_mode = "deterministic-no-judge", False

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        """Score the produced answer rather than substituting an expected output."""
        self.success = correct(self.case, QuestionOutcome.model_validate_json(test_case.actual_output))
        self.score = float(self.success)
        self.reason = "Answer matches independent evidence expectations" if self.success else "Answer mismatch"
        return self.score

    async def a_measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        """Reuse local scoring without external calls."""
        return self.measure(test_case)

    @property
    def __name__(self) -> str:
        """Identify the access/citation/numeric release gate."""
        return "Verified question answer correctness"


def score(case: Golden, result: QuestionOutcome) -> None:
    """Build an EvaluationDataset from the real public application result."""
    dataset = EvaluationDataset()
    dataset.add_test_case(LLMTestCase(input=question(case), actual_output=result.model_dump_json(),
        expected_output=case.model_dump_json(), retrieval_context=[
            item.model_dump_json() for item in (*result.document_evidence, *result.report_evidence)]))
    assert_test(dataset.test_cases[0], [AnswerCorrectness(case)], run_async=False)


@pytest.mark.parametrize("case", DATA.cases, ids=lambda c: c.id)
def test_offline_answer_enforcement(case: Golden) -> None:
    """Scripted enforcement is not evidence of real model selection quality."""
    score(case, asyncio.run(execute(case)))


@pytest.mark.skipif(environ.get("HR_RUN_QUESTION_ANSWER_EVALS") != "1",
                   reason="Paid synthetic synthesis and Groq judge require explicit approval")
@pytest.mark.parametrize("case", LIVE, ids=lambda c: c.id)
@pytest.mark.parametrize("repeat", range(3))
def test_live_answer_quality(case: Golden, repeat: int) -> None:
    """Measure Google claim selection and supported coverage separately from routing."""
    config = ModelConfig(groq_chat="openai/gpt-oss-120b", max_attempts=1, max_output_tokens=2048)
    async def run():
        async with open_document_model(config, environ) as model:
            return await execute(case, model)
    result = asyncio.run(run())
    score(case, result)
    dataset = EvaluationDataset()
    expected = ("Include the exact 20 leave days policy with a PDF citation. " if case.documents else "")
    expected += ("Report headcount of 6 people for January 2026. " if case.reports else "")
    expected += f"Outcome must be {case.status}; explain missing sources or ask for clarification as appropriate."
    dataset.add_test_case(LLMTestCase(input=question(case), actual_output=result.answer,
        expected_output=expected, retrieval_context=[
            item.model_dump_json() for item in (*result.document_evidence, *result.report_evidence)]))
    with open_groq_chat(config, environ) as transport:
        metric = GEval(name="Supported answer coverage", threshold=0.95, async_mode=False,
            model=GroqJudge(StructuredChat(transport, config), config.groq_chat),
            evaluation_steps=["Check every claim against the permitted evidence and expected outcome.",
                "Require all requested available facts, correct units and dates, and explicit partial labeling or abstention.",
                "Reject invented relationships between policy and report results."],
            evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT,
                SingleTurnParams.EXPECTED_OUTPUT, SingleTurnParams.RETRIEVAL_CONTEXT])
        assert_test(dataset.test_cases[0], [metric], run_async=False)
