"""Offline DEV-85 probes, safe errors and content-free audit contracts."""

import logging
from unittest.mock import MagicMock, Mock
from uuid import UUID, uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
import psycopg
from pydantic import ValidationError
import pytest

from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
from hr_intelligence_platform.backend.adapters.readiness import PostgresReadiness
from hr_intelligence_platform.backend.domain.audit import AuditEvent
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.main import create_app


def connector_with_result(row=(True, True)):
    """Build a bounded probe collaborator without a database or network."""
    connector = MagicMock(role=DatabaseRole.APPLICATION)
    connection = connector.pool.connection.return_value.__enter__.return_value
    connection.execute.return_value.fetchone.return_value = row
    return connector, connection


@pytest.mark.parametrize("row", [(False, True), (True, False), None, (None, True)])
def test_incompatible_database_fails_closed(row):
    connector, _ = connector_with_result(row)
    with pytest.raises(ProviderUnavailable):
        PostgresReadiness((connector,)).check()


def test_every_required_pool_is_probed_read_only():
    pairs = [connector_with_result() for _ in range(3)]
    PostgresReadiness(tuple(pair[0] for pair in pairs)).check()
    for connector, connection in pairs:
        connector.pool.connection.assert_called_once_with(timeout=5)
        assert connection.execute.call_args_list[0].args == ("SET TRANSACTION READ ONLY",)
        assert connection.execute.call_args_list[1].args == ("SET LOCAL statement_timeout = '5s'",)


def test_empty_and_failed_pool_are_unready_without_private_details():
    with pytest.raises(ProviderUnavailable):
        PostgresReadiness(()).check()
    connector, _ = connector_with_result()
    connector.pool.connection.side_effect = psycopg.OperationalError("private-marker")
    with pytest.raises(ProviderUnavailable) as error:
        PostgresReadiness((connector,)).check()
    assert "private-marker" not in str(error.value)


def test_liveness_is_independent_and_no_database_is_never_ready():
    with TestClient(create_app()) as client:
        assert client.get("/health").json() == {"status": "ok"}
        response = client.get("/ready")
        assert response.status_code == 503
        assert response.json()["correlation_id"] == response.headers["x-correlation-id"]


def test_readiness_runs_off_event_loop_and_cleans_state():
    import asyncio

    probe = Mock()

    def check():
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()

    probe.check.side_effect = check
    app = create_app(readiness=probe)
    with TestClient(app) as client:
        assert client.get("/ready").json() == {"status": "ready"}
    assert not hasattr(app.state, "readiness")


@pytest.mark.parametrize("kind,status", [("missing", 404), ("method", 405),
                                         ("http", 403), ("unexpected", 500)])
def test_all_errors_are_correlated_and_do_not_log_contents(kind, status, caplog):
    app = create_app()

    @app.get("/fixture/{kind}")
    def fail(kind: str):
        if kind == "http":
            raise HTTPException(403, detail="private-marker %PDF-sensitive")
        raise RuntimeError("private-marker %PDF-sensitive")

    with TestClient(app) as client, caplog.at_level(logging.INFO):
        method = client.post if kind == "method" else client.get
        path = "/missing/private-marker" if kind == "missing" else "/fixture/" + kind
        response = method(path + "?token=private-marker", headers={
            "authorization": "Bearer private-marker", "x-correlation-id": "private-marker",
        })
    assert response.status_code == status
    if status == 405:
        assert response.headers["allow"] == "GET"
    identifier = response.json()["correlation_id"]
    assert UUID(identifier).version == 4
    assert identifier == response.headers["x-correlation-id"]
    records = [r for r in caplog.records if r.name.endswith("backend.main")]
    assert len(records) == 1
    assert records[0].correlation_id == identifier
    assert records[0].status_code == status
    assert records[0].exc_info is None
    assert "private-marker" not in response.text
    # httpx's test-client logger logs the synthetic URL; inspect the app exporter.
    assert "private-marker" not in repr([r.__dict__ for r in records])
    assert "%PDF-sensitive" not in caplog.text


@pytest.mark.parametrize("overrides", [
    {"action": "'; DROP SCHEMA app; --"}, {"outcome": "raw-document-text"},
    {"latency_ms": -1}, {"latency_ms": True}, {"latency_ms": 2**31},
    {"evidence_ids": [uuid4()] * 109}, {"pdf": "%PDF-sensitive"},
])
def test_audit_rejects_untrusted_metadata(overrides):
    values = dict(correlation_id=uuid4(), action="access", outcome="allowed", latency_ms=0)
    values.update(overrides)
    with pytest.raises(ValidationError):
        AuditEvent(**values)


@pytest.mark.parametrize("role", [DatabaseRole.INGESTION, DatabaseRole.RETRIEVAL, DatabaseRole.REPORTING])
def test_audit_requires_application_write_role(role):
    with pytest.raises(ValueError):
        PostgresAuditWriter(Mock(role=role))


def test_audit_failure_is_not_silently_discarded(caplog):
    connector = Mock(role=DatabaseRole.APPLICATION)
    connector.transaction.side_effect = psycopg.OperationalError("private-marker")
    scope = TrustedScope(tenant_id=uuid4(), principal_id=uuid4())
    event = AuditEvent(correlation_id=uuid4(), action="access", outcome="failed", latency_ms=1)
    with pytest.raises(ProviderUnavailable) as error:
        PostgresAuditWriter(connector).append(scope, event)
    assert "private-marker" not in str(error.value) + caplog.text


def test_operational_logging_failure_does_not_break_request(monkeypatch):
    """Optional request telemetry and mandatory durable audit have distinct contracts."""
    logger = logging.getLogger("hr_intelligence_platform.backend.main")
    monkeypatch.setattr(logger, "info", Mock(side_effect=RuntimeError("private-marker")))
    with TestClient(create_app()) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert UUID(response.headers["x-correlation-id"]).version == 4
