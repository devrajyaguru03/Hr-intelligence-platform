"""Verify the LangSmith POC and its outbound metadata without live services."""

from json import dumps, loads
from unittest.mock import Mock

import pytest
from requests import Response, Session

from hr_intelligence_platform.backend import model_poc
from hr_intelligence_platform.backend.adapters import telemetry
from hr_intelligence_platform.backend.adapters.model_config import ModelConfigurationError


def test_synthetic_poc_reports_expected_failover_and_operations():
    trace = model_poc.run_model_poc()
    assert trace.outcome == "complete"
    assert [step.name for step in trace.steps] == [
        "route", "embed_documents", "embed_query", "synthesize",
    ]
    assert [(attempt.provider, attempt.outcome) for attempt in trace.steps[0].children] == [
        ("google", "daily_quota"), ("groq", "complete"),
    ]
    assert all(trace.start <= step.start <= step.end <= trace.end for step in trace.steps)


def test_langsmith_export_contains_only_metadata_and_links_steps(monkeypatch):
    client = Mock()
    factory = Mock(return_value=client)
    monkeypatch.setattr(telemetry, "Client", factory)
    trace = model_poc.run_model_poc()
    assert telemetry.export_model_trace(trace, {"LANGSMITH_API_KEY": "synthetic-export-key"})
    runs = [call.kwargs for call in client.create_run.call_args_list]
    assert len(runs) == 10
    assert runs[0]["id"] == trace.run_id
    assert all(run["trace_id"] == trace.run_id for run in runs)
    assert runs[2]["parent_run_id"] == runs[1]["id"]
    assert runs[3]["parent_run_id"] == runs[1]["id"]
    assert runs[2]["extra"]["metadata"] == {
        "provider": "google", "model": "gemini-3.8-flash", "outcome": "daily_quota",
        "synthetic": True,
    }
    assert all(run["inputs"] == run["outputs"] == {} for run in runs)
    payload = dumps(runs, default=str)
    for private in ("synthetic-export-key", "Northstar", "18 annual leave days"):
        assert private not in payload
    assert factory.call_args.kwargs["session"].trust_env is False
    client.close.assert_called_once()


def test_export_failure_is_safe_and_closes_client(monkeypatch, capsys, caplog):
    client = Mock()
    client.create_run.side_effect = RuntimeError("synthetic provider diagnostics")
    monkeypatch.setattr(telemetry, "Client", Mock(return_value=client))
    assert telemetry.export_model_trace(model_poc.run_model_poc(), {
        "LANGSMITH_API_KEY": "synthetic-export-key",
    }) is False
    client.create_run.assert_called_once()
    client.close.assert_called_once()
    assert "synthetic provider diagnostics" not in capsys.readouterr().out
    assert "synthetic provider diagnostics" not in caplog.text


def test_missing_export_key_prevents_client_setup(monkeypatch):
    factory = Mock()
    monkeypatch.setattr(telemetry, "Client", factory)
    with pytest.raises(ModelConfigurationError, match="LANGSMITH_API_KEY"):
        telemetry.export_model_trace(model_poc.run_model_poc(), {})
    factory.assert_not_called()



def test_installed_sdk_posts_only_to_the_fixed_endpoint(monkeypatch):
    requests = []

    def send(_session, request, **kwargs):
        requests.append(request)
        response = Response()
        response.status_code = 201
        response.url = request.url
        response.request = request
        response._content = b"{}"
        return response

    monkeypatch.setenv("LANGSMITH_RUNS_ENDPOINTS", '{"https://unrelated.invalid": "synthetic-key"}')
    monkeypatch.delenv("LANGSMITH_ENDPOINT", raising=False)
    monkeypatch.delenv("LANGCHAIN_ENDPOINT", raising=False)
    monkeypatch.setattr(Session, "send", send)
    trace = model_poc.run_model_poc()
    assert telemetry.export_model_trace(trace, {"LANGSMITH_API_KEY": "synthetic-export-key"})
    assert len(requests) == 10
    assert all(request.url == "https://api.smith.langchain.com/runs" for request in requests)
    for request in requests:
        payload = loads(request.body)
        assert payload["inputs"] == payload["outputs"] == {}
        assert "runtime" not in payload["extra"]
        assert payload["trace_id"] == str(trace.run_id)
