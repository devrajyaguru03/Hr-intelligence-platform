"""Exercise process entry points without opening network connections."""

import subprocess
import sys
from unittest.mock import Mock
from uuid import UUID

from fastapi.testclient import TestClient
import pytest

from hr_intelligence_platform.backend import main, worker
from hr_intelligence_platform.backend.adapters import resources
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
from hr_intelligence_platform.backend.api.errors import public_error
from hr_intelligence_platform.backend.api.questions import QuestionRequest
from hr_intelligence_platform.backend.application.citations import CitationService
from hr_intelligence_platform.backend.domain.errors import (
    ApplicationError, InaccessibleObject, ProviderUnavailable, UnsupportedMetric,
    UnsupportedUpload, UploadTooLarge,
)


def test_business_imports_need_no_http_database_or_agent_runtime():
    code = """
import importlib
import pkgutil
import sys
for name in ('fastapi', 'httpx', 'streamlit', 'langgraph', 'psycopg', 'psycopg_pool'):
    sys.modules[name] = None
for layer in ('domain', 'application'):
    package = importlib.import_module('hr_intelligence_platform.backend.' + layer)
    for item in pkgutil.iter_modules(package.__path__):
        importlib.import_module(package.__name__ + '.' + item.name)
assert 'hr_intelligence_platform.backend.adapters.postgres' not in sys.modules
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=10)


@pytest.mark.parametrize(("failure", "status"), [
    (UnsupportedUpload, 415), (UploadTooLarge, 413), (ProviderUnavailable, 503),
    (InaccessibleObject, 404), (UnsupportedMetric, 422), (ApplicationError, 500),
])
def test_public_errors_hide_private_details(failure, status):
    code, payload = public_error(failure("private synthetic detail"), UUID(int=1))
    assert code == status
    assert payload.correlation_id == UUID(int=1)
    assert "private" not in payload.model_dump_json()


def test_inaccessible_objects_have_same_http_response():
    app = main.create_app()

    @app.get("/fixture/{reason}")
    def inaccessible(reason: str):
        raise InaccessibleObject(reason)

    with TestClient(app) as client:
        for reason in ("missing", "wrong-tenant", "revoked"):
            response = client.get("/fixture/" + reason)
            assert response.status_code == 404
            body = response.json()
            assert body["message"] == "Object not found"
            assert UUID(body["correlation_id"]).version == 4


def test_api_wires_and_closes_its_scoped_connectors(monkeypatch):
    connectors = [Mock() for _ in range(3)]
    constructor = Mock(side_effect=connectors)
    monkeypatch.setattr(resources, "PostgresConnector", constructor)
    build = Mock()
    with TestClient(main.create_app(build)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        build.assert_called_once_with(*connectors)
        assert isinstance(client.app.state.citations, CitationService)
        api = client.app
    assert not hasattr(api.state, "citations")
    assert [c.args[0] for c in constructor.call_args_list] == [
        DatabaseRole.APPLICATION, DatabaseRole.RETRIEVAL, DatabaseRole.REPORTING,
    ]
    for connector in connectors:
        connector.pool.open.assert_called_once_with(wait=True, timeout=5)
        connector.pool.close.assert_called_once_with()


def test_startup_failure_closes_all_attempted_pools(monkeypatch):
    connectors = [Mock(), Mock()]
    connectors[1].pool.open.side_effect = RuntimeError("unavailable")
    monkeypatch.setattr(resources, "PostgresConnector", Mock(side_effect=connectors))
    build = Mock()
    with pytest.raises(RuntimeError, match="unavailable"), TestClient(main.create_app(build)):
        pytest.fail("startup must fail")
    build.assert_not_called()
    for connector in connectors:
        connector.pool.close.assert_called_once_with()


def test_worker_builds_with_only_ingestion_role(monkeypatch):
    constructor = Mock()
    monkeypatch.setattr(resources, "PostgresConnector", constructor)
    build = Mock()
    with worker.worker_resources(build) as dependencies:
        assert dependencies is build.return_value
        build.assert_called_once_with(constructor.return_value)
    constructor.assert_called_once_with(DatabaseRole.INGESTION)
    constructor.return_value.pool.close.assert_called_once_with()

def test_invalid_http_payload_hides_submitted_values():
    app = main.create_app()

    @app.post("/fixture")
    def accept(payload: QuestionRequest):
        return payload

    with TestClient(app) as client:
        response = client.post("/fixture", json={"question": "Synthetic?", "tenant_id": "private"})
    assert response.status_code == 422
    assert response.json()["message"] == "Invalid request"
    assert UUID(response.json()["correlation_id"]).version == 4
    assert "private" not in response.text


def test_enabled_api_validates_model_before_opening_database_pools(monkeypatch):
    from hr_intelligence_platform.backend.adapters.model_config import ModelConfigurationError

    monkeypatch.setenv("HR_MODELS_ENABLED", "1")
    monkeypatch.setenv("HR_GOOGLE_CHAT_MODEL", "private-synthetic-config")
    connector = Mock()
    monkeypatch.setattr(main, "open_connector", connector)
    with pytest.raises(ModelConfigurationError, match="Invalid model candidate") as error:
        with TestClient(main.create_app(Mock())):
            pytest.fail("startup must fail")
    assert "private-synthetic-config" not in str(error.value)
    connector.assert_not_called()


def test_enabled_api_requires_credentials_without_opening_a_connection(monkeypatch):
    from hr_intelligence_platform.backend.adapters.model_config import ModelConfigurationError

    monkeypatch.setenv("HR_MODELS_ENABLED", "1")
    monkeypatch.delenv("HR_GOOGLE_CHAT_MODEL", raising=False)
    monkeypatch.delenv("HR_GROQ_CHAT_MODEL", raising=False)
    monkeypatch.delenv("HR_EMBEDDING_DIMENSIONS", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(ModelConfigurationError, match="GOOGLE_API_KEY"):
        with TestClient(main.create_app()):
            pytest.fail("startup must fail")


def test_model_enabled_startup_preserves_health_and_cleans_up(monkeypatch):
    monkeypatch.setenv("HR_MODELS_ENABLED", "1")
    monkeypatch.delenv("HR_GOOGLE_CHAT_MODEL", raising=False)
    monkeypatch.delenv("HR_GROQ_CHAT_MODEL", raising=False)
    monkeypatch.delenv("HR_EMBEDDING_DIMENSIONS", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "synthetic-test-credential")
    app = main.create_app()
    with TestClient(app) as client:
        assert app.state.model_resources.model is not None
        assert client.get("/health").json() == {"status": "ok"}
    assert not hasattr(app.state, "model_resources")
