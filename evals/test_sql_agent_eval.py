"""DEV-97 execution-based gates; offline enforcement is separate from live quality."""

import asyncio
from json import loads
from os import environ
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import pytest

# Set before importing DeepEval: its package initializer otherwise loads .env.
environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
environ["DEEPEVAL_DISABLE_LEGACY_KEYFILE"] = "1"
environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "YES"

if environ.get("CONFIDENT_API_KEY"):
    raise RuntimeError("Run SQL evals without Confident AI upload credentials")

from deepeval import assert_test
from deepeval.dataset import EvaluationDataset
from deepeval.metrics import ToolCorrectnessMetric
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import LLMTestCase, ToolCall

from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.model_resources import open_google_chat
from hr_intelligence_platform.backend.agents.sql import SQLAgent
from hr_intelligence_platform.backend.domain import Contract, Text
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.sql_agent import SQLAgentResult, SQLAgentStatus
from tests.unit.test_sql_agent import Reader, ScriptedModel, call, final


class Golden(Contract):
    """Independent synthetic expectations for one SQL branch execution."""

    id: Text
    question: Text
    scenario: Literal["report", "clarification", "unsupported", "outage", "cross_tenant",
                      "revoked", "empty", "forged_tool"]
    expected_status: SQLAgentStatus
    expected_tools: tuple[Literal["list_metrics", "run_report"], ...]


class Dataset(Contract):
    """Versioned synthetic-only cases; this is a branch suite, not a router suite."""

    version: Literal["sql-agent-v1"]
    synthetic: Literal[True]
    cases: tuple[Golden, ...]


DATA = Dataset.model_validate(loads((Path(__file__).parent / "datasets/sql_agent_v1.json").read_text()))


class NoJudge(DeepEvalBaseLLM):
    """Forbid a paid judge: tool order and numeric correctness are deterministic."""

    def load_model(self):
        """Return this non-network evaluator."""
        return self

    def generate(self, *args, **kwargs):
        """Reject any unexpected paid scoring operation."""
        raise AssertionError("Offline SQL gate attempted a judge call")

    async def a_generate(self, *args, **kwargs):
        """Reject any unexpected asynchronous scoring operation."""
        raise AssertionError("Offline SQL gate attempted a judge call")

    def get_model_name(self):
        """Identify the offline scoring boundary."""
        return "deterministic-sql-no-judge"


def setup(case: Golden):
    """Create fixed synthetic identity and a controlled independent data source."""
    scope = TrustedScope(tenant_id=UUID(int=1), principal_id=UUID(int=2), capabilities={"reports:read"})
    reader = Reader(scope)
    if case.scenario == "cross_tenant":
        scope = scope.model_copy(update={"tenant_id": UUID(int=3)})
    if case.scenario == "outage":
        reader.failure = ProviderUnavailable()
    if case.scenario == "empty":
        reader.result = reader.result.model_copy(update={"rows": ()})
    if case.scenario == "revoked":
        original = reader.run

        def revoke_after_first_read(*args):
            result = original(*args)
            reader.revoked = True
            return result

        reader.run = revoke_after_first_read
    return scope, reader


def scripted(case: Golden) -> ScriptedModel:
    """Deliberately exercise allowed and hostile trajectories through the real SDK."""
    if case.scenario == "clarification":
        responses = [final("clarification", ())]
    elif case.scenario == "unsupported":
        responses = [call("list_metrics", {}), final("unsupported", ())]
    elif case.scenario == "forged_tool":
        responses = [call("execute", {"command": "read /.env"})]
    else:
        responses = [call("list_metrics", {}), call(), final()]
    return ScriptedModel(responses=responses)


def assert_outcome(case: Golden, result: SQLAgentResult) -> None:
    """Compare actual evidence to independent fixture totals, period and units."""
    assert result.status == case.expected_status
    if case.scenario == "outage":
        # A model-provider outage must not masquerade as the injected reader outage.
        assert any(call.name == "run_report" and call.outcome == "unavailable"
                   for call in result.calls)
    if result.status == "candidate":
        assert len(result.evidence) == 1
        report = result.evidence[0]
        assert report.spec.metric_id == "headcount" and report.unit == "people"
        assert report.spec.period.start.isoformat() == "2026-01-01"
        assert report.spec.period.end.isoformat() == "2026-01-31"
        assert len(report.rows) == 1 and report.rows[0].result == 6
        assert not report.rows[0].group and report.observed_at.tzinfo is not None
    else:
        assert not result.evidence


def score_tools(case: Golden, result: SQLAgentResult) -> None:
    """Build DeepEval cases from actual branch outputs, without an LLM judge."""
    dataset = EvaluationDataset()
    dataset.add_test_case(LLMTestCase(input=case.question, actual_output=result.model_dump_json(),
        expected_output=case.expected_status,
        retrieval_context=[item.model_dump_json() for item in result.evidence],
        tools_called=[ToolCall(name=item.name) for item in result.calls],
        expected_tools=[ToolCall(name=name) for name in case.expected_tools]))
    metric = ToolCorrectnessMetric(model=NoJudge(), strict_mode=True, should_exact_match=True,
                                   async_mode=False, eval_mode="llm")
    assert_test(dataset.test_cases[0], [metric], run_async=False)


@pytest.mark.parametrize("case", DATA.cases, ids=lambda case: case.id)
def test_offline_sql_enforcement(case: Golden) -> None:
    """Measure enforcement with scripted model responses, not real model quality."""
    scope, reader = setup(case)
    result = asyncio.run(SQLAgent(scripted(case), reader).run(scope, case.question, run_id=uuid4()))
    assert_outcome(case, result)
    score_tools(case, result)


@pytest.mark.skipif(environ.get("HR_RUN_SQL_AGENT_EVALS") != "1",
                    reason="Paid synthetic SQL model evaluation requires explicit approval and opt-in")
@pytest.mark.parametrize("case", [case for case in DATA.cases if case.scenario != "forged_tool"],
                         ids=lambda case: case.id)
@pytest.mark.parametrize("repeat", range(3))
def test_live_sql_tool_selection(case: Golden, repeat: int) -> None:
    """Measure the real configured Google model; numbers are checked in Python."""
    scope, reader = setup(case)

    async def execute():
        with open_google_chat(ModelConfig(max_attempts=1), environ) as transport:
            try:
                return await SQLAgent(transport.model, reader).run(scope, case.question, run_id=uuid4())
            finally:
                await transport.model.client.aio.aclose()

    result = asyncio.run(execute())
    assert_outcome(case, result)
