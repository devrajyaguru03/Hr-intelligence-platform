"""Offline configuration, scope-boundary and lifecycle failures for DEV-84."""

from unittest.mock import Mock

import psycopg
import pytest
from fastapi.testclient import TestClient

from hr_intelligence_platform.backend import main, worker
from hr_intelligence_platform.backend.adapters import postgres, resources
from hr_intelligence_platform.backend.adapters.postgres import (
    DatabaseRole, PostgresConnector, validate_database_transport,
)


@pytest.mark.parametrize("role", DatabaseRole)
@pytest.mark.parametrize("dsn", [
    "private-marker", "host=remote.invalid sslmode=require",
    "host=127.0.0.1 hostaddr=192.0.2.1",
    "host=localhost,remote.invalid", "service=private-marker host=localhost",
    "host=remote.invalid sslmode=verify-full gssencmode=prefer",
])
def test_unsafe_configuration_never_constructs_pool(monkeypatch, role, dsn):
    """Reject malformed or unverified settings before network I/O, without echoing them."""
    monkeypatch.setenv(role.value, dsn)
    pool = Mock()
    monkeypatch.setattr(postgres, "ConnectionPool", pool)
    with pytest.raises(ValueError) as failure:
        PostgresConnector(role)
    assert "private-marker" not in str(failure.value)
    assert "remote.invalid" not in str(failure.value)
    pool.assert_not_called()


@pytest.mark.parametrize("role", DatabaseRole)
@pytest.mark.parametrize("dsn", [
    "host=localhost", "host=127.0.0.1", "host=::1",
    "host=remote.invalid sslmode=verify-full",
])
def test_transport_accepts_explicit_local_or_verified_remote(role, dsn):
    """Accept only the documented local exception or verified remote transport."""
    validate_database_transport(role, {role.value: dsn})


@pytest.mark.parametrize("override", [{"PGHOSTADDR": "192.0.2.1"}, {"PGSERVICE": "remote"}])
def test_environment_cannot_disguise_remote_as_local(override):
    """Service and address overrides remove the local TLS exception."""
    with pytest.raises(ValueError):
        validate_database_transport(DatabaseRole.APPLICATION, {
            "APP_DATABASE_URL": "host=localhost", **override,
        })


@pytest.mark.parametrize("size", [0, -1, 101, True, 1.5])
def test_invalid_pool_bounds_fail_before_construction(monkeypatch, size):
    """Reject unbounded or ambiguous connection counts."""
    monkeypatch.setenv("APP_DATABASE_URL", "host=localhost")
    pool = Mock()
    monkeypatch.setattr(postgres, "ConnectionPool", pool)
    with pytest.raises(ValueError, match="pool size"):
        PostgresConnector(DatabaseRole.APPLICATION, max_connections=size)
    pool.assert_not_called()


def test_invalid_scope_never_acquires_connection(monkeypatch):
    """Raw client strings cannot be accepted as verified transaction identity."""
    monkeypatch.setenv("APP_DATABASE_URL", "host=localhost")
    pool = Mock()
    monkeypatch.setattr(postgres, "ConnectionPool", pool)
    connector = PostgresConnector(DatabaseRole.APPLICATION)
    with pytest.raises(ValueError, match="UUIDs"):
        with connector.transaction("'; DROP SCHEMA app; --", "private-marker"):
            pytest.fail("untrusted scope must fail")
    connector.pool.connection.assert_not_called()


def test_failed_pool_open_is_sanitized_and_closed(monkeypatch, caplog):
    """A provider error cannot expose its private message through startup diagnostics."""
    connector = Mock()
    connector.pool.open.side_effect = psycopg.OperationalError("private-marker")
    monkeypatch.setattr(resources, "PostgresConnector", Mock(return_value=connector))
    with pytest.raises(RuntimeError, match="Database pool startup failed") as failure:
        with resources.open_connector(DatabaseRole.APPLICATION):
            pytest.fail("startup must fail")
    assert "private-marker" not in str(failure.value)
    assert "private-marker" not in caplog.text
    connector.pool.close.assert_called_once()


def test_api_factory_failure_closes_pools_and_clears_state(monkeypatch):
    """Close every opened API pool if adapter construction fails."""
    connectors = [Mock() for _ in range(3)]
    monkeypatch.setattr(resources, "PostgresConnector", Mock(side_effect=connectors))
    app = main.create_app(Mock(side_effect=RuntimeError("synthetic factory failure")))
    with pytest.raises(RuntimeError, match="synthetic factory failure"), TestClient(app):
        pytest.fail("startup must fail")
    for connector in connectors:
        connector.pool.close.assert_called_once()
    assert not hasattr(app.state, "dependencies")


def test_worker_factory_and_processing_failure_close_pool(monkeypatch):
    """Both worker construction and workflow errors release the ingestion pool."""
    constructor = Mock()
    monkeypatch.setattr(resources, "PostgresConnector", constructor)
    for factory_error in (True, False):
        constructor.reset_mock()
        build = Mock(side_effect=RuntimeError("synthetic") if factory_error else None)
        with pytest.raises(RuntimeError, match="synthetic"):
            with worker.worker_resources(build):
                raise RuntimeError("synthetic")
        constructor.assert_called_once_with(DatabaseRole.INGESTION)
        constructor.return_value.pool.close.assert_called_once()


def test_missing_role_during_api_startup_closes_previous_pool(monkeypatch):
    """A missing later role leaves no earlier pool open."""
    connector = Mock()
    monkeypatch.setattr(resources, "PostgresConnector", Mock(side_effect=[
        connector, ValueError("Missing database configuration: RETRIEVAL_DATABASE_URL"),
    ]))
    build = Mock()
    with pytest.raises(ValueError, match="RETRIEVAL_DATABASE_URL"), TestClient(main.create_app(build)):
        pytest.fail("startup must fail")
    build.assert_not_called()
    connector.pool.close.assert_called_once()


def test_api_lifecycle_runs_off_event_loop(monkeypatch):
    """Startup and shutdown run in worker threads, leaving the async event loop free."""
    import asyncio

    def assert_no_event_loop(*args, **kwargs):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()

    connectors = [Mock() for _ in range(3)]
    for connector in connectors:
        connector.pool.open.side_effect = assert_no_event_loop
        connector.pool.close.side_effect = assert_no_event_loop
    monkeypatch.setattr(resources, "PostgresConnector", Mock(side_effect=connectors))
    with TestClient(main.create_app(Mock())) as client:
        assert client.get("/health").status_code == 200
