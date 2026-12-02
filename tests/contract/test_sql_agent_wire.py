"""Native Gemini tool schemas and graph round-trip without network or credentials."""

import asyncio
from json import dumps, loads
from uuid import uuid4

import httpx
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import SecretStr

from hr_intelligence_platform.backend.agents.sql import SQLAgent
from tests.unit.test_sql_agent import ARGS, Reader
from hr_intelligence_platform.backend.domain.identity import TrustedScope


def test_gemini_reporting_schema_and_deadline_round_trip() -> None:
    """Verify post-middleware provider schemas expose neither identity nor SQL."""
    scope = TrustedScope(tenant_id=uuid4(), principal_id=uuid4(), capabilities={"reports:read"})
    reader = Reader(scope)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = loads(request.content)
        requests.append(body)
        declarations = [item for group in body["tools"] for item in group.get("functionDeclarations", [])]
        assert {item["name"] for item in declarations} == {"list_metrics", "run_report"}
        report = next(item for item in declarations if item["name"] == "run_report")
        assert set(report["parameters"]["properties"]) == {"metric", "period", "dimensions", "filters"}
        assert "tenant_id" not in str(declarations) and "principal_id" not in str(declarations)
        assert str(scope.tenant_id) not in str(body) and str(scope.principal_id) not in str(body)
        assert 0 < request.extensions["timeout"]["read"] <= 30
        if len(requests) == 1:
            parts = [{"functionCall": {"name": "run_report", "args": ARGS}}]
        else:
            assert "functionResponse" in str(body["contents"])
            parts = [{"text": dumps({"outcome": "reports", "report_indices": [0]})}]
        return httpx.Response(200, json={"candidates": [{"finishReason": "STOP",
            "content": {"role": "model", "parts": parts}}]})

    model = ChatGoogleGenerativeAI(model="gemini-3.8-flash", api_key=SecretStr("synthetic-test-key"),
        vertexai=False, client_options="https://generativelanguage.googleapis.com", retries=1,
        client_args={"transport": httpx.MockTransport(respond)}, max_tokens=1024)

    async def execute():
        try:
            return await SQLAgent(model, reader).run(scope, "Headcount January 2026", run_id=uuid4())
        finally:
            await model.client.aio.aclose()

    try:
        result = asyncio.run(execute())
    finally:
        model.client.close()
    assert result.status == "candidate" and result.evidence == (reader.result,)
    assert len(requests) == 2
