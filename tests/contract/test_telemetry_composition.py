"""Offline integration across API, real SDK graphs, embedding adapter and exporter."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langsmith.run_helpers import get_tracing_context
import pytest

from hr_intelligence_platform.backend import main
from hr_intelligence_platform.backend.adapters import operational_telemetry as module
from hr_intelligence_platform.backend.adapters.models import GoogleEmbedder
from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.question_resources import open_question_service
from hr_intelligence_platform.backend.agents.document import DocumentAgent
from hr_intelligence_platform.backend.agents.sql import SQLAgent
from hr_intelligence_platform.backend.domain.errors import PermissionDenied
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.questions import QuestionCommand
from tests.unit.test_document_agent import ScriptedModel as BaseScriptedModel, Reader, call, draft
from tests.unit.test_operational_telemetry import MemorySink, PRIVATE
from tests.unit.test_pdf_ingestion import setup, process
from tests.unit.test_questions import Audit, PASSAGE as DOCUMENT, SCOPE


class ScriptedModel(BaseScriptedModel):
    """Assert that real framework model calls retain disabled automatic tracing."""

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        assert get_tracing_context()["enabled"] is False
        return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)


@pytest.mark.parametrize("path,status,outcome", [("/health", 200, "complete"),
    ("/ready", 503, "failed"), ("/unknown", 404, "denied")])
def test_api_correlates_safe_operational_records_and_closes_lifespan(monkeypatch, path, status, outcome):
    sink = MemorySink()
    @contextmanager
    def resource(environment):
        yield module.OperationalTelemetry(sink)
    monkeypatch.setattr(main, "open_operational_telemetry", resource)
    app = main.create_app()
    with TestClient(app) as client:
        response = client.get(path, headers={"authorization": "Bearer " + PRIVATE,
            "x-correlation-id": PRIVATE})
    trace = sink.traces[0]
    assert response.status_code == status
    assert trace.correlation_id == UUID(response.headers["x-correlation-id"])
    assert trace.outcome == outcome and PRIVATE not in trace.model_dump_json()
    assert not hasattr(app.state, "telemetry")


def test_api_continues_when_telemetry_sink_is_unavailable(monkeypatch):
    @contextmanager
    def resource(environment):
        yield module.OperationalTelemetry(Mock(emit=Mock(side_effect=RuntimeError(PRIVATE))))
    monkeypatch.setattr(main, "open_operational_telemetry", resource)
    with TestClient(main.create_app()) as client:
        assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("revoked,wrong_tenant", [(False, False), (True, False), (False, True)])
def test_actual_document_sdk_callbacks_keep_access_controls_and_metadata_only(monkeypatch, revoked, wrong_tenant):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    scope = SCOPE if not wrong_tenant else SCOPE.model_copy(update={"tenant_id": uuid4()})
    reader = Reader(SCOPE, (DOCUMENT,))
    reader.revoked = revoked
    model = ScriptedModel(responses=[call(), draft(DOCUMENT)])
    async def execute():
        with telemetry.trace("http_request", uuid4()):
            return await DocumentAgent(model, reader, callbacks=tuple(telemetry.callbacks("document"))).run(
                scope, PRIVATE, run_id=uuid4())
    result = asyncio.run(execute())
    names = {s.name for s in sink.traces[0].spans}
    assert {"document-agent", "model", "search_passages"} <= names
    assert result.status == ("insufficient_evidence" if revoked or wrong_tenant else "candidate")
    serialized = sink.traces[0].model_dump_json()
    assert PRIVATE not in serialized and DOCUMENT.excerpt not in serialized
    assert str(scope.tenant_id) not in serialized and str(scope.principal_id) not in serialized


@pytest.mark.parametrize("agent_class,role", [(DocumentAgent, "document"), (SQLAgent, "sql")])
def test_denied_identity_never_calls_models_or_exposes_identity(agent_class, role):
    telemetry = module.OperationalTelemetry(MemorySink())
    model = ScriptedModel(responses=[])
    scope = TrustedScope(tenant_id=uuid4(), principal_id=uuid4())
    async def execute():
        with telemetry.trace("http_request", uuid4()):
            with pytest.raises(PermissionDenied):
                await agent_class(model, Mock(), callbacks=tuple(telemetry.callbacks(role))).run(
                    scope, PRIVATE, run_id=uuid4())
    asyncio.run(execute())
    assert not model.seen


def test_question_composition_routes_under_one_correlation_with_raw_tracing_disabled(monkeypatch):
    from contextlib import asynccontextmanager
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    model = ScriptedModel(responses=[AIMessage(content='{"route":"clarify","ambiguities":["date"]}',
        response_metadata={"finish_reason": "STOP"},
        usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7})])
    @asynccontextmanager
    async def resource(*args):
        yield model
    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.question_resources.open_document_model", resource)
    identifier = uuid4()
    async def execute():
        async with open_question_service(ModelConfig(), {}, passages=Mock(), reports=Mock(),
                                        audit=Audit(), telemetry=telemetry) as service:
            with telemetry.trace("http_request", identifier):
                return await service.ask(SCOPE, QuestionCommand(question=PRIVATE), run_id=identifier)
    result = asyncio.run(execute())
    assert result.status == "clarification"
    trace = sink.traces[0]
    assert {"question-workflow", "route", "clarify", "model"} <= {s.name for s in trace.spans}
    assert next(s for s in trace.spans if s.name == "model").usage.total_tokens == 7
    assert PRIVATE not in trace.model_dump_json()


def test_question_composition_records_document_and_synthesis_roles_without_duplicate_usage(monkeypatch):
    from contextlib import asynccontextmanager
    from json import dumps
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    model = ScriptedModel(responses=[
        AIMessage(content='{"route":"document","ambiguities":[]}', response_metadata={"finish_reason": "STOP"}),
        call(), draft(DOCUMENT),
        AIMessage(content=dumps({"abstain": False, "document_claims": [
            {"chunk_id": str(DOCUMENT.chunk_id), "quote": DOCUMENT.excerpt}], "report_claims": []}),
            response_metadata={"finish_reason": "STOP"})])
    @asynccontextmanager
    async def resource(*args):
        yield model
    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.question_resources.open_document_model", resource)
    async def execute():
        async with open_question_service(ModelConfig(), {}, passages=Reader(SCOPE, (DOCUMENT,)),
                                        reports=Mock(), audit=Audit(), telemetry=telemetry) as service:
            with telemetry.trace("http_request", uuid4()):
                return await service.ask(SCOPE, QuestionCommand(question=PRIVATE))
    result = asyncio.run(execute())
    assert result.status == "complete"
    models = [span for span in sink.traces[0].spans if span.name == "model"]
    assert len(models) == 4
    assert [s.role for s in models] == ["route", "document", "document", "synthesis"]


def test_sql_sdk_records_approved_tools_and_model_usage():
    from tests.unit.test_sql_agent import Reader as ReportReader, call as report_call
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    model = ScriptedModel(responses=[report_call("list_metrics", {}), report_call(),
        AIMessage(content='{"outcome":"reports","report_indices":[0]}',
            usage_metadata={"input_tokens": 6, "output_tokens": 2, "total_tokens": 8})])
    async def execute():
        with telemetry.trace("http_request", uuid4()):
            return await SQLAgent(model, ReportReader(SCOPE), callbacks=tuple(telemetry.callbacks("sql"))).run(
                SCOPE, PRIVATE, run_id=uuid4())
    result = asyncio.run(execute())
    assert result.status == "candidate"
    trace = sink.traces[0]
    assert {"sql-agent", "list_metrics", "run_report", "model"} <= {s.name for s in trace.spans}
    assert sum(s.usage.total_tokens for s in trace.spans if s.usage) == 8
    assert PRIVATE not in trace.model_dump_json()


@pytest.mark.parametrize("provider_fails", [False, True])
def test_real_ingestion_graph_preserves_progress_and_reports_node_failures(provider_fails):
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    store, extractor, embedder, chunker = setup()
    if provider_fails:
        from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
        embedder.embed.side_effect = ProviderUnavailable(PRIVATE)
    outcome = process(store, extractor, embedder, chunker, telemetry=telemetry)
    trace = sink.traces[0]
    assert trace.correlation_id == store.lease.submission.job_id
    assert outcome == trace.outcome == ("retry" if provider_fails else "complete")
    names = {span.name for span in trace.spans}
    assert {"extract", "chunk", "embed"} <= names
    if not provider_fails:
        assert {"stage", "publish"} <= names
    else:
        assert next(s for s in trace.spans if s.name == "embed").outcome == "failed"
    assert PRIVATE not in trace.model_dump_json()
    assert str(store.lease.scope.tenant_id) not in trace.model_dump_json()


def test_google_embedding_adapter_reports_usage_without_text_or_vectors():
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    client = Mock()
    client.models.embed_content.return_value = SimpleNamespace(
        embeddings=[SimpleNamespace(values=[1.0] + [0.0] * 767)],
        usage_metadata=SimpleNamespace(prompt_token_count=4, total_token_count=4))
    embedder = GoogleEmbedder(client, ModelConfig(), telemetry=telemetry)
    with telemetry.trace("ingestion", uuid4()):
        vector = embedder.embed(ModelConfig().profile("synthetic"), (PRIVATE,))
    assert len(vector[0]) == 768
    assert sink.traces[0].spans[0].usage.input_tokens == 4
    assert PRIVATE not in sink.traces[0].model_dump_json()
