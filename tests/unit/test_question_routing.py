"""Validate native async routing, untrusted responses, privacy and cancellation."""

import asyncio
from contextlib import asynccontextmanager
from json import dumps
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from langsmith.run_helpers import get_tracing_context

from hr_intelligence_platform.backend.adapters.question_routing import StructuredQuestionRouter
from hr_intelligence_platform.backend.adapters.question_resources import open_question_service
from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.application.cited_answers import CitedQuestionService
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from tests.unit.test_questions import Audit


@pytest.mark.parametrize("route", ["document", "sql", "both", "clarify"])
def test_native_structured_routing_uses_no_tools_or_raw_traces(route):
    async def invoke(messages, **kwargs):
        assert get_tracing_context()["enabled"] is False
        assert kwargs["config"]["callbacks"] == []
        assert kwargs["response_json_schema"]["additionalProperties"] is False
        assert kwargs["http_options"]["timeout"] == 1000
        assert len(messages) == 2 and "private synthetic question" in messages[1].content
        return AIMessage(content=dumps({"route": route, "ambiguities": []}),
                         response_metadata={"finish_reason": "STOP"})
    model = SimpleNamespace(ainvoke=invoke)
    result = asyncio.run(StructuredQuestionRouter(model).decide("private synthetic question", remaining_seconds=1))
    assert result.route == route


@pytest.mark.parametrize("response", [
    '{"route":"shell"}', '{"route":"sql","tenant_id":"synthetic-secret"}',
    '{"route":"both","ambiguities":["date"]}', '{"route":"sql","ambiguities":["permission"]}',
    'not JSON synthetic-secret', 'x' * 4097,
])
def test_invalid_router_output_fails_safely(response, caplog):
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content=response,
        response_metadata={"finish_reason": "STOP"})))
    with pytest.raises(ProviderUnavailable) as error:
        asyncio.run(StructuredQuestionRouter(model).decide("Synthetic question", remaining_seconds=1))
    assert "synthetic-secret" not in str(error.value) + caplog.text


@pytest.mark.parametrize("response", [
    AIMessage(content='{"route":"sql"}', response_metadata={"finish_reason": "MAX_TOKENS"}),
    AIMessage(content='{"route":"sql"}', tool_calls=[{"name": "shell", "args": {}, "id": "x"}],
              response_metadata={"finish_reason": "STOP"}),
])
def test_incomplete_or_tool_call_responses_are_rejected(response):
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=response))
    with pytest.raises(ProviderUnavailable):
        asyncio.run(StructuredQuestionRouter(model).decide("Synthetic question", remaining_seconds=1))


def test_router_cancellation_closes_pending_native_call():
    async def execute():
        started, closed = asyncio.Event(), asyncio.Event()
        async def invoke(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        task = asyncio.create_task(StructuredQuestionRouter(SimpleNamespace(ainvoke=invoke)).decide(
            "Synthetic question", remaining_seconds=1))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
    asyncio.run(execute())


@pytest.mark.parametrize("fails", [False, True])
def test_question_composition_owns_model_lifetime(monkeypatch, fails):
    state = []
    @asynccontextmanager
    async def model_resource(*args):
        state.append("opened")
        try:
            yield SimpleNamespace()
        finally:
            state.append("closed")
    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.question_resources.open_document_model", model_resource)
    async def execute():
        async with open_question_service(ModelConfig(), {}, passages=object(), reports=object(), audit=Audit()) as service:
            assert isinstance(service, CitedQuestionService)
            if fails:
                raise RuntimeError("Synthetic caller failure")
    if fails:
        with pytest.raises(RuntimeError):
            asyncio.run(execute())
    else:
        asyncio.run(execute())
    assert state == ["opened", "closed"]
