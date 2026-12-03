"""Groq judge's real HTTP wire, strict schema, call budgets and safe errors."""

import asyncio
from json import dumps, loads
from os import environ

environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
environ["DEEPEVAL_DISABLE_LEGACY_KEYFILE"] = "1"
environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "YES"

import httpx
import pytest
from deepeval.metrics.g_eval.schema import ReasonScore
from pydantic import BaseModel

from evals.evaluators.groq_judge import GroqJudge
from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.models import GroqChat, StructuredChat
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable


def judge(handler):
    config = ModelConfig(groq_chat="openai/gpt-oss-120b", max_attempts=1, max_output_tokens=2048)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return client, GroqJudge(StructuredChat(GroqChat(client, config.groq_chat, config.max_output_tokens),
        config), config.groq_chat)


def response(value):
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": dumps(value)}}]})


def test_judge_adapts_deepeval_schema_to_groq_strict_wire_and_retains_score():
    calls = []
    def handle(request):
        body = loads(request.content)
        calls.append(body)
        schema = body["response_format"]["json_schema"]["schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == {"reason", "score"}
        assert body["model"] == "openai/gpt-oss-120b" and body["max_completion_tokens"] == 2048
        assert request.url.host == "api.groq.com" and "tools" not in body
        return response({"reason": "Synthetic evidence supports the answer.", "score": 10})
    client, model = judge(handle)
    with client:
        result = model.generate("Synthetic rubric", ReasonScore)
        assert isinstance(result, ReasonScore) and result.score == 10
        assert model.get_model_name() == "openai/gpt-oss-120b"
        asyncio.run(model.a_generate("Synthetic rubric", ReasonScore))
        with pytest.raises(ProviderUnavailable, match="limits"):
            model.generate("Synthetic rubric", ReasonScore)
    assert len(calls) == 2


@pytest.mark.parametrize("value", [{"reason": "synthetic-secret", "score": 11},
    {"reason": "synthetic-secret", "score": -1}, {"score": 10},
    {"reason": "synthetic-secret", "score": 10, "tenant_id": "forged"}])
def test_invalid_judge_output_fails_safely(value, caplog):
    client, model = judge(lambda _: response(value))
    with client, pytest.raises(ProviderUnavailable) as error:
        model.generate("Synthetic rubric", ReasonScore)
    assert "synthetic-secret" not in str(error.value) + caplog.text


@pytest.mark.parametrize("prompt", ["x" * 32769, "\ud800", None])
def test_invalid_judge_input_never_calls_provider(prompt):
    def handle(request):
        pytest.fail("Invalid input must not reach the provider")
    client, model = judge(handle)
    with client, pytest.raises(ProviderUnavailable):
        model.generate(prompt, ReasonScore)


def test_unsupported_schema_never_calls_provider():
    class Unknown(BaseModel):
        command: str
    def handle(request):
        pytest.fail("Unsupported schema must not reach the provider")
    client, model = judge(handle)
    with client, pytest.raises(ProviderUnavailable, match="schema"):
        model.generate("Synthetic rubric", Unknown)


def test_real_geval_accepts_the_groq_judge_without_a_default_provider():
    from deepeval.metrics import GEval
    from deepeval.test_case import LLMTestCase, SingleTurnParams
    client, model = judge(lambda _: response({"reason": "The synthetic result is supported.", "score": 10}))
    with client:
        metric = GEval(name="Synthetic support", model=model, threshold=0.95, async_mode=False,
            evaluation_steps=["Check the result against expected output."],
            evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT])
        assert metric.measure(LLMTestCase(input="Headcount?", actual_output="6 people", expected_output="6 people")) == 1.0
        assert metric.is_successful()
