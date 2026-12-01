"""Offline checks for the provider boundary and its call budgets."""

from json import loads
from math import hypot
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from google.genai.errors import APIError

from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.models import (
    ChatAnswerModel, GoogleEmbedder, GroqChat, StructuredChat,
)
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable


def _quota(quota_id: str) -> APIError:
    return APIError(429, {"error": {"status": "RESOURCE_EXHAUSTED", "details": [{
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [{"quotaId": quota_id}],
    }]}})


def test_daily_quota_switches_chat_once_with_same_payload():
    config = ModelConfig()
    primary = Mock()
    primary.generate.side_effect = _quota("GenerateRequestsPerDayPerProjectPerModel")
    fallback = Mock()
    fallback.generate.return_value = '{"route":"document"}'
    assert ChatAnswerModel(StructuredChat(primary, config, fallback=fallback)).route("What is the leave policy?") == "document"
    primary.generate.assert_called_once()
    fallback.generate.assert_called_once()
    assert primary.generate.call_args.args[:3] == fallback.generate.call_args.args[:3]


@pytest.mark.parametrize("result", [
    '{"route":"shell"}',
    '{"route":"sql","extra":"private synthetic text"}',
    '{"route":',
])
def test_invalid_outputs_fail_without_forwarding_payload_or_falling_back(result, caplog):
    primary = Mock()
    primary.generate.return_value = result
    fallback = Mock()
    model = ChatAnswerModel(StructuredChat(primary, ModelConfig(), fallback=fallback))
    with pytest.raises(ProviderUnavailable, match="^Model provider unavailable$") as error:
        model.route("private synthetic text")
    assert error.value.__context__ is None
    assert "private synthetic text" not in caplog.text
    fallback.generate.assert_not_called()
    primary.generate.assert_called_once()


def test_only_transient_failure_is_retried():
    primary = Mock()
    primary.generate.side_effect = [httpx.ReadTimeout("private upstream"), '{"route":"sql"}']
    fallback = Mock()
    model = ChatAnswerModel(StructuredChat(primary, ModelConfig(), fallback=fallback))
    assert model.route("Show headcount for June 2026") == "sql"
    assert primary.generate.call_count == 2
    assert all(0 < call.args[3] <= 6 for call in primary.generate.call_args_list)
    fallback.generate.assert_not_called()


@pytest.mark.parametrize("error", [
    _quota("GenerateRequestsPerMinutePerProjectPerModel"),
    APIError(429, {"error": {"status": "RESOURCE_EXHAUSTED", "details": {"bad": "shape"}}}),
    APIError(401, {"error": {"message": "private provider diagnostic"}}),
])
def test_short_or_unknown_quota_and_auth_errors_do_not_trigger_failover(error):
    primary = Mock()
    primary.generate.side_effect = error
    fallback = Mock()
    model = ChatAnswerModel(StructuredChat(primary, ModelConfig(), fallback=fallback))
    with pytest.raises(ProviderUnavailable, match="^Model provider unavailable$"):
        model.route("What is the leave policy?")
    primary.generate.assert_called_once()
    fallback.generate.assert_not_called()


def test_both_providers_failing_stop_after_one_fallback():
    primary = Mock()
    primary.generate.side_effect = _quota("PerDay")
    fallback = Mock()
    fallback.generate.side_effect = httpx.ReadTimeout("Synthetic")
    model = ChatAnswerModel(StructuredChat(primary, ModelConfig(), fallback=fallback))
    with pytest.raises(ProviderUnavailable):
        model.route("What is the leave policy?")
    primary.generate.assert_called_once()
    fallback.generate.assert_called_once()


def test_groq_sends_schema_to_fixed_endpoint_and_rejects_incomplete_output():
    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.groq.com/openai/v1/chat/completions"
        body = loads(request.content)
        assert body["max_completion_tokens"] == 1024
        assert body["response_format"]["json_schema"]["strict"] is True
        assert "tools" not in body
        return httpx.Response(200, json={"choices": [{"finish_reason": "length"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        model = ChatAnswerModel(StructuredChat(GroqChat(client, "openai/gpt-oss-20b", 1024), ModelConfig()))
        with pytest.raises(ProviderUnavailable):
            model.route("Which office is eligible?")


def _embedding_client(*vectors):
    client = Mock()
    client.models.embed_content.return_value = SimpleNamespace(
        embeddings=[SimpleNamespace(values=vector) for vector in vectors],
    )
    return client


def test_embedder_preserves_order_and_distinguishes_query_from_documents():
    client = _embedding_client([2.0] * 768, [3.0] + [0.0] * 767)
    config = ModelConfig()
    embedder = GoogleEmbedder(client, config)
    profile = config.profile("pilot-v1")
    vectors = embedder.embed(profile, ("one", "two"))
    assert tuple(map(len, vectors)) == (768, 768)
    assert hypot(*vectors[0]) == pytest.approx(1)
    assert vectors[1][0] == 1
    assert client.models.embed_content.call_args.kwargs["contents"] == ["one", "two"]
    config_sent = client.models.embed_content.call_args.kwargs["config"]
    assert config_sent.task_type == "RETRIEVAL_DOCUMENT"
    assert config_sent.http_options.retry_options.attempts == 1
    client.models.embed_content.return_value.embeddings.pop()
    assert len(embedder.embed_query(profile, "query")) == 768
    assert client.models.embed_content.call_args.kwargs["config"].task_type == "RETRIEVAL_QUERY"


@pytest.mark.parametrize("vectors", [
    (), ([1.0] * 767,), ([float("nan")] * 768,), ([0.0] * 768,), (None,),
    ([1.0] * 768, [1.0] * 768),
])
def test_embedding_rejects_wrong_counts_dimensions_or_invalid_values(vectors):
    client = _embedding_client(*vectors)
    config = ModelConfig()
    with pytest.raises(ProviderUnavailable):
        GoogleEmbedder(client, config).embed(config.profile("pilot-v1"), ("one",))
    client.models.embed_content.assert_called_once()


@pytest.mark.parametrize("texts", [(), (" ",), ("é" * 3000,), ("valid",) * 17, ("1234" * 450,) * 5])
def test_embedding_batch_limits_fail_before_network(texts):
    client = Mock()
    config = ModelConfig()
    with pytest.raises(ProviderUnavailable):
        GoogleEmbedder(client, config).embed(config.profile("pilot-v1"), texts)
    client.models.embed_content.assert_not_called()


def test_embedding_rejects_vectors_from_other_index_dimensions():
    client = Mock()
    config = ModelConfig()
    other = ModelConfig(dimensions=1536).profile("other")
    with pytest.raises(ProviderUnavailable, match="profile mismatch"):
        GoogleEmbedder(client, config).embed(other, ("one",))
    client.models.embed_content.assert_not_called()


def test_synthesis_without_evidence_abstains_locally():
    primary = Mock()
    fallback = Mock()
    model = ChatAnswerModel(StructuredChat(primary, ModelConfig(), fallback=fallback))
    assert "insufficient evidence" in model.synthesize("How many staff?", (), ())
    primary.generate.assert_not_called()
    fallback.generate.assert_not_called()
