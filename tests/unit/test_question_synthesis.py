"""Tool-free structured synthesis: wire limits, privacy and native cancellation."""

import asyncio
from json import dumps
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from langsmith.run_helpers import get_tracing_context

from hr_intelligence_platform.backend.adapters.question_synthesis import StructuredAnswerSynthesizer
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from tests.unit.test_question_verification import draft, execution


def test_native_synthesis_sends_only_bounded_evidence_with_raw_tracing_disabled():
    async def invoke(messages, **kwargs):
        assert get_tracing_context()["enabled"] is False
        assert kwargs["config"]["callbacks"] == []
        assert kwargs["response_json_schema"]["additionalProperties"] is False
        assert kwargs["http_options"]["timeout"] == 1000
        assert "tools" not in kwargs and "tenant_id" not in messages[1].content
        assert len(messages) == 2 and "private synthetic question" in messages[1].content
        return AIMessage(content=dumps(draft()), response_metadata={"finish_reason": "STOP"})
    value = asyncio.run(StructuredAnswerSynthesizer(SimpleNamespace(ainvoke=invoke)).draft(
        "private synthetic question", execution(), remaining_seconds=1))
    assert value == dumps(draft())


@pytest.mark.parametrize("response", [
    AIMessage(content='{"abstain":false,"answer":"synthetic-secret"}', response_metadata={"finish_reason": "STOP"}),
    AIMessage(content='{"abstain":false,"abstain":true}', response_metadata={"finish_reason": "STOP"}),
    AIMessage(content='{"abstain":true}', response_metadata={"finish_reason": "MAX_TOKENS"}),
    AIMessage(content='{"abstain":true}', tool_calls=[{"name": "shell", "args": {}, "id": "x"}],
              response_metadata={"finish_reason": "STOP"}),
    AIMessage(content="x" * 32769, response_metadata={"finish_reason": "STOP"}),
    AIMessage(content="synthetic-secret not JSON", response_metadata={"finish_reason": "STOP"}),
    AIMessage(content='{"abstain":true}'),
])
def test_untrusted_synthesis_fails_without_disclosing_content(response, caplog):
    synth = StructuredAnswerSynthesizer(SimpleNamespace(ainvoke=AsyncMock(return_value=response)))
    with pytest.raises(ProviderUnavailable) as error:
        asyncio.run(synth.draft("Synthetic?", execution(), remaining_seconds=1))
    assert "synthetic-secret" not in str(error.value) + caplog.text


@pytest.mark.parametrize("seconds", [0, -1, 31, float("nan"), float("inf")])
def test_invalid_budget_starts_no_provider_call(seconds):
    call = AsyncMock()
    with pytest.raises(ProviderUnavailable):
        asyncio.run(StructuredAnswerSynthesizer(SimpleNamespace(ainvoke=call)).draft(
            "Synthetic?", execution(), remaining_seconds=seconds))
    call.assert_not_called()


def test_oversized_total_evidence_starts_no_provider_call():
    from tests.unit.test_questions import REPORT
    from hr_intelligence_platform.backend.domain.metrics import DimensionValue, ReportRow
    row = ReportRow(group=(DimensionValue(dimension="department", value="x" * 8192),), result=6)
    report = REPORT.model_copy(update={"rows": (row,) * 100})
    call = AsyncMock()
    with pytest.raises(ProviderUnavailable):
        asyncio.run(StructuredAnswerSynthesizer(SimpleNamespace(ainvoke=call)).draft(
            "Synthetic?", execution(report_evidence=(report,)), remaining_seconds=1))
    call.assert_not_called()


def test_synthesis_cancellation_closes_pending_native_call():
    async def run():
        started, closed = asyncio.Event(), asyncio.Event()
        async def invoke(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        synth = StructuredAnswerSynthesizer(SimpleNamespace(ainvoke=invoke))
        task = asyncio.create_task(synth.draft("Synthetic?", execution(), remaining_seconds=1))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
    asyncio.run(run())
