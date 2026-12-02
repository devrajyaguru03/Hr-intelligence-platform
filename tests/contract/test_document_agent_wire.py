"""Exercise native Gemini function calls through the real SDK without network I/O."""

import asyncio
from json import dumps, loads
from uuid import uuid4

import httpx
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import SecretStr

from evals.document_agent import SyntheticPassages, case_scope, load_goldens
from hr_intelligence_platform.backend.agents.document import DocumentAgent


def test_gemini_tool_schema_timeout_and_graph_round_trip():
    data = load_goldens()
    case = data.cases[0]
    requests = []

    def respond(request):
        requests.append(loads(request.content))
        body = requests[-1]
        declarations = [item for group in body["tools"] for item in group.get("functionDeclarations", [])]
        assert {item["name"] for item in declarations} == {"search_passages", "get_page"}
        assert "tenant_id" not in str(declarations) and "principal_id" not in str(declarations)
        assert 0 < request.extensions["timeout"]["read"] <= 30
        assert request.url.host == "generativelanguage.googleapis.com"
        if len(requests) == 1:
            parts = [{"functionCall": {"name": "search_passages", "args": {"query": "annual leave", "k": 5}}}]
        else:
            assert "functionResponse" in str(body["contents"])
            parts = [{"text": dumps({"abstain": False, "claims": [{"chunk_id": str(data.evidence.chunk_id), "quote": data.evidence.excerpt}]})}]
        return httpx.Response(200, json={"candidates": [{"finishReason": "STOP",
            "content": {"role": "model", "parts": parts}}]})

    model = ChatGoogleGenerativeAI(model="gemini-3.8-flash", api_key=SecretStr("synthetic-test-key"),
        vertexai=False, client_options="https://generativelanguage.googleapis.com", retries=1,
        client_args={"transport": httpx.MockTransport(respond)}, max_tokens=1024)

    async def execute():
        try:
            return await DocumentAgent(model, SyntheticPassages(data, case)).run(
                case_scope(data, case), case.question, run_id=uuid4())
        finally:
            await model.client.aio.aclose()

    try:
        result = asyncio.run(execute())
    finally:
        model.client.close()
    assert result.status == "candidate"
    assert result.evidence == (data.evidence,)
    assert len(requests) == 2
