"""Exercise the installed SDK and its error format through an offline transport."""

import httpx
from google.genai import Client
from google.genai.types import HttpOptions
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import SecretStr

from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.models import (
    ChatAnswerModel, GoogleChat, GoogleEmbedder, GroqChat, StructuredChat,
)


def test_google_wire_daily_quota_uses_groq_once():
    calls = []

    def respond(request):
        calls.append(request.url.host)
        if request.url.host == "generativelanguage.googleapis.com":
            return httpx.Response(429, json={"error": {
                "code": 429, "status": "RESOURCE_EXHAUSTED",
                "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                             "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}],
            }})
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": '{"route":"both"}'},
        }]})

    transport = httpx.MockTransport(respond)
    google = ChatGoogleGenerativeAI(
        model="gemini-3.8-flash", api_key=SecretStr("synthetic-test-key"),
        vertexai=False, client_options="https://generativelanguage.googleapis.com",
        client_args={"transport": transport}, retries=1,
    )
    try:
        with httpx.Client(transport=transport) as client:
            chat = StructuredChat(
                GoogleChat(google), ModelConfig(), fallback=GroqChat(client, "openai/gpt-oss-20b", 1024),
            )
            assert ChatAnswerModel(chat).route("How many staff do we have and what is our leave policy?") == "both"
    finally:
        google.client.close()
    assert calls == ["generativelanguage.googleapis.com", "api.groq.com"]


def test_google_wire_batches_independent_embedding_inputs():
    from json import loads

    def respond(request):
        assert request.url.path.endswith(":batchEmbedContents")
        body = loads(request.content)
        requests = body["requests"]
        assert [entry["content"]["parts"][0]["text"] for entry in requests] == ["first", "second"]
        assert all(entry["outputDimensionality"] == 768 for entry in requests)
        assert all(entry["taskType"] == "RETRIEVAL_DOCUMENT" for entry in requests)
        assert request.extensions["timeout"]["read"] <= 6
        return httpx.Response(200, json={"embeddings": [
            {"values": [1.0] * 768}, {"values": [0.0, 1.0] * 384},
        ]})

    config = ModelConfig()
    with Client(vertexai=False, api_key="synthetic-test-key", http_options=HttpOptions(
        base_url="https://generativelanguage.googleapis.com",
        client_args={"transport": httpx.MockTransport(respond)},
    )) as client:
        vectors = GoogleEmbedder(client, config).embed(config.profile("test-v1"), ("first", "second"))
        assert len(vectors) == 2
        assert vectors[0][0] > 0
        assert vectors[1][0] == 0


def test_google_chat_sends_schema_deadline_and_consumes_a_completed_response():
    from json import loads

    def respond(request):
        config = loads(request.content)["generationConfig"]
        assert request.headers["X-Server-Timeout"] == "30"
        assert config["responseMimeType"] == "application/json"
        assert config["maxOutputTokens"] == 1024
        assert config["thinkingConfig"]["thinking_level"] == "LOW"
        assert config["responseJsonSchema"]["properties"]["route"]["enum"] == [
            "document", "sql", "both", "clarify",
        ]
        assert request.extensions["timeout"]["read"] <= 6
        return httpx.Response(200, json={"candidates": [{
            "finishReason": "STOP",
            "content": {"role": "model", "parts": [{"text": '{"route":"sql"}'}]},
        }]})

    google = ChatGoogleGenerativeAI(
        model="gemini-3.8-flash", api_key=SecretStr("synthetic-test-key"),
        vertexai=False, client_options="https://generativelanguage.googleapis.com",
        client_args={"transport": httpx.MockTransport(respond)}, retries=1, max_tokens=1024, thinking_level="low",
    )
    try:
        answer_model = ChatAnswerModel(StructuredChat(GoogleChat(google), ModelConfig()))
        assert answer_model.route("What was headcount in June 2026?") == "sql"
    finally:
        google.client.close()
