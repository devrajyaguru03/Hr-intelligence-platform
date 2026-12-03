"""Exporter privacy, bounded resource use, isolation and optional-failure contracts."""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from threading import Event
from unittest.mock import MagicMock, Mock
from types import SimpleNamespace
from uuid import uuid4

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from pydantic import ValidationError
import pytest

from hr_intelligence_platform.backend.adapters import operational_telemetry as module
from hr_intelligence_platform.backend.domain.telemetry import OperationalTrace, TokenUsage

PRIVATE = "synthetic-secret-employee@example.invalid"


class MemorySink:
    """Keep only immutable safe records for offline assertions."""

    def __init__(self):
        self.traces = []

    def emit(self, trace):
        self.traces.append(trace)


def response(usage=None):
    return LLMResult(generations=[[ChatGeneration(message=AIMessage(content=PRIVATE,
        usage_metadata=usage, response_metadata={"nested": {"secret": PRIVATE}}))]])


def test_nested_inputs_outputs_errors_metadata_and_unknown_names_never_reach_transport(caplog):
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    callback = telemetry.callbacks("document")[0]
    identifier, model_id, tool_id = uuid4(), uuid4(), uuid4()
    with telemetry.trace("http_request", identifier), caplog.at_level(logging.INFO):
        callback.on_chain_start({"nested": PRIVATE}, {"identity": PRIVATE}, run_id=uuid4(), name=PRIVATE)
        callback.on_chat_model_start({"secret": PRIVATE}, [[PRIVATE]], run_id=model_id,
                                     metadata={"tenant_id": PRIVATE})
        callback.on_llm_end(response({"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}), run_id=model_id)
        callback.on_tool_start({"name": "search_passages", "nested": PRIVATE}, PRIVATE,
                               run_id=tool_id, inputs={"query": PRIVATE})
        callback.on_tool_error(RuntimeError(PRIVATE), run_id=tool_id)
    client = Mock()
    module.post_operational_trace(client, sink.traces[0], "synthetic-test")
    payloads = [call.kwargs for call in client.create_run.call_args_list]
    serialized = json.dumps(payloads, default=str)
    assert PRIVATE not in serialized + caplog.text + sink.traces[0].model_dump_json()
    assert len(payloads) == 3
    assert all(payload["inputs"] == payload["outputs"] == {} for payload in payloads)
    model = next(p for p in payloads if p["run_type"] == "llm")
    assert model["extra"]["metadata"]["usage_metadata"]["total_tokens"] == 5
    assert model["extra"]["metadata"]["ls_model_name"] == "gemini-3.8-flash"
    assert all(p["extra"]["metadata"]["correlation_id"] == str(identifier) for p in payloads)
    assert next(p for p in payloads if p["name"] == "search_passages")["extra"]["metadata"]["outcome"] == "failed"


def test_default_is_metadata_only_with_no_cloud_client(monkeypatch, caplog):
    cloud = Mock(side_effect=AssertionError("Cloud is disabled"))
    monkeypatch.setattr(module, "open_langsmith", cloud)
    with caplog.at_level(logging.INFO), module.open_operational_telemetry({}) as telemetry:
        with telemetry.trace("http_request", uuid4()):
            pass
    cloud.assert_not_called()
    assert any(record.msg == "operation" for record in caplog.records)


def test_sdk_transport_hides_content_runtime_proxies_and_retries(monkeypatch):
    from hr_intelligence_platform.backend.adapters import document_telemetry
    constructor = Mock()
    session = MagicMock()
    monkeypatch.setattr(document_telemetry, "Client", constructor)
    monkeypatch.setattr(document_telemetry, "Session", session)
    with document_telemetry.open_langsmith({"LANGSMITH_API_KEY": "synthetic-placeholder"}):
        pass
    options = constructor.call_args.kwargs
    assert options["hide_inputs"] is options["hide_outputs"] is True
    assert options["omit_traced_runtime_info"] is True
    assert options["timeout_ms"] == 2000 and options["retry_config"].total == 0
    assert set(options["api_urls"]) == {"https://api.smith.langchain.com"}
    assert options["session"].trust_env is False and options["session"].max_redirects == 0
    constructor.return_value.close.assert_called_once()


@pytest.mark.parametrize("usage", [None, {"input_tokens": -1, "output_tokens": 2, "total_tokens": 1},
    {"input_tokens": True, "output_tokens": 2, "total_tokens": 3},
    {"input_tokens": 3, "output_tokens": 2, "total_tokens": 1}])
def test_untrusted_usage_is_unknown_without_exposing_invalid_values(usage):
    from types import SimpleNamespace
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    callback, key = telemetry.callbacks("sql")[0], uuid4()
    with telemetry.trace("http_request", uuid4()):
        callback.on_chat_model_start({}, [], run_id=key)
        callback.on_llm_end(SimpleNamespace(generations=[[SimpleNamespace(
            message=SimpleNamespace(usage_metadata=usage))]]), run_id=key)
    assert sink.traces[0].spans[0].usage is None


def test_request_concurrency_threads_and_late_callbacks_stay_isolated():
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    callback = telemetry.callbacks("sql")[0]
    ids = [uuid4(), uuid4()]
    async def execute():
        ready = [asyncio.Event(), asyncio.Event()]
        async def request(index):
            key = uuid4()
            with telemetry.trace("http_request", ids[index]):
                callback.on_chat_model_start({}, [], run_id=key)
                ready[index].set()
                await ready[1-index].wait()
                await asyncio.to_thread(callback.on_llm_end, response(), run_id=key)
            callback.on_chat_model_start({}, [], run_id=uuid4())
        await asyncio.gather(request(0), request(1))
    asyncio.run(execute())
    assert {t.correlation_id for t in sink.traces} == set(ids)
    assert all(len(t.spans) == 1 and t.spans[0].parent_id == t.trace_id for t in sink.traces)


def test_span_budget_cancellation_and_retry_ids_are_bounded():
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink)
    callback, identifier = telemetry.callbacks("sql")[0], uuid4()
    for _ in range(2):
        with telemetry.trace("ingestion", identifier):
            for _ in range(300):
                callback.on_chat_model_start({}, [], run_id=uuid4())
    assert all(len(t.spans) == 256 and t.dropped_spans == 44 for t in sink.traces)
    assert all(s.outcome == "cancelled" for t in sink.traces for s in t.spans)
    assert sink.traces[0].trace_id != sink.traces[1].trace_id


def test_optional_sink_and_logging_failure_do_not_change_work(monkeypatch):
    telemetry = module.OperationalTelemetry(Mock(emit=Mock(side_effect=RuntimeError(PRIVATE))))
    with telemetry.trace("http_request", uuid4()):
        result = "complete"
    assert result == "complete"
    monkeypatch.setattr(module, "logging", SimpleNamespace(getLogger=Mock(side_effect=RuntimeError(PRIVATE))))
    sink = module.QueuedTelemetrySink({})
    sink.emit(OperationalTrace(correlation_id=uuid4(), name="http_request", outcome="complete",
        start=datetime.now(timezone.utc), end=datetime.now(timezone.utc)))


def test_cloud_failure_and_full_queue_are_safe_and_nonblocking(monkeypatch, caplog):
    entered, release = Event(), Event()
    @contextmanager
    def blocked_cloud(environment):
        entered.set()
        assert release.wait(5)
        raise RuntimeError(PRIVATE)
        yield
    monkeypatch.setattr(module, "open_langsmith", blocked_cloud)
    sink = module.QueuedTelemetrySink({"HR_TELEMETRY_ENABLED": "1"}, capacity=1)
    telemetry = module.OperationalTelemetry(sink)
    with caplog.at_level(logging.INFO):
        sink.start()
        try:
            with telemetry.trace("http_request", uuid4()):
                pass
            assert entered.wait(5)
            for _ in range(2):
                with telemetry.trace("http_request", uuid4()):
                    pass
        finally:
            release.set()
            sink.close()
    assert not sink._thread.is_alive()
    assert PRIVATE not in caplog.text
    assert any(r.msg == "telemetry_dropped" for r in caplog.records)
    assert any(r.msg == "telemetry_export_failed" for r in caplog.records)


@pytest.mark.parametrize("environment", [{"HR_TELEMETRY_ENABLED": PRIVATE}, {"LANGSMITH_PROJECT": "../" + PRIVATE}])
def test_invalid_configuration_is_safe(environment):
    with pytest.raises(ValueError) as error:
        module.QueuedTelemetrySink(environment)
    assert PRIVATE not in str(error.value)


def test_forged_record_is_rejected_before_transport():
    trace = OperationalTrace(correlation_id=uuid4(), name="http_request", outcome="complete",
        start=datetime.now(timezone.utc), end=datetime.now(timezone.utc)).model_copy(update={"name": PRIVATE})
    client = Mock()
    with pytest.raises(ValidationError):
        module.post_operational_trace(client, trace, "synthetic-test")
    client.create_run.assert_not_called()


def test_embedding_usage_model_and_profile_are_content_free():
    sink = MemorySink()
    telemetry = module.OperationalTelemetry(sink, embedding_dimensions=1536)
    with telemetry.trace("ingestion", uuid4()):
        with telemetry.embedding() as measurement:
            measurement.usage = TokenUsage(input_tokens=7, output_tokens=0, total_tokens=7)
    client = Mock()
    module.post_operational_trace(client, sink.traces[0], "synthetic-test")
    metadata = client.create_run.call_args.kwargs["extra"]["metadata"]
    assert metadata["embedding_dimensions"] == 1536
    assert metadata["ls_model_name"] == "gemini-embedding-001"
    assert metadata["usage_metadata"]["input_tokens"] == 7
