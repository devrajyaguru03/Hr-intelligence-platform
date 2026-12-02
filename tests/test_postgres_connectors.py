"""Run the integration checks against a provisioned pgvector test database."""

import os
from uuid import uuid4

import pytest

from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole, PostgresConnector


@pytest.mark.parametrize("role", DatabaseRole)
def test_missing_role_configuration(monkeypatch, role):
    monkeypatch.delenv(role.value, raising=False)
    with pytest.raises(ValueError, match=role.value):
        PostgresConnector(role)


@pytest.mark.integration
@pytest.mark.parametrize("role", DatabaseRole)
def test_scoped_transaction(role):
    if os.getenv("HR_RUN_DB_TESTS") != "1":
        pytest.skip("Set HR_RUN_DB_TESTS=1 with dedicated test role DSNs")
    connector = PostgresConnector(role, max_connections=1)
    connector.pool.open(wait=True, timeout=5)
    try:
        tenant, principal = uuid4(), uuid4()
        with connector.transaction(tenant, principal) as conn:
            assert conn.execute(
                "SELECT current_setting('app.tenant_id'), current_setting('app.principal_id')"
            ).fetchone() == (str(tenant), str(principal))
            read_only = conn.execute("SHOW transaction_read_only").fetchone()[0]
            assert (read_only == "on") == (role in (DatabaseRole.RETRIEVAL, DatabaseRole.REPORTING))
            if role in (DatabaseRole.INGESTION, DatabaseRole.RETRIEVAL):
                vector = conn.execute("SELECT '[1,2]'::vector").fetchone()[0]
                assert vector.to_list() == [1, 2]
        with connector.pool.connection() as conn:
            assert conn.execute(
                "SELECT nullif(current_setting('app.tenant_id', true), ''), "
                "nullif(current_setting('app.principal_id', true), '')"
            ).fetchone() == (None, None)
    finally:
        connector.pool.close()


@pytest.mark.parametrize("role", DatabaseRole)
@pytest.mark.parametrize("value", ["", None])
def test_empty_configuration_does_not_open_pool(
    monkeypatch: pytest.MonkeyPatch, role: DatabaseRole, value: str | None
) -> None:
    """Reject absent role configuration before constructing a database pool."""
    from unittest.mock import Mock

    pool = Mock()
    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.postgres.ConnectionPool", pool)
    if value is None:
        monkeypatch.delenv(role.value, raising=False)
    else:
        monkeypatch.setenv(role.value, value)
    with pytest.raises(ValueError) as error:
        PostgresConnector(role)
    assert str(error.value) == f"Missing database configuration: {role.value}"
    pool.assert_not_called()


@pytest.mark.parametrize("role", DatabaseRole)
def test_role_pool_configuration(
    monkeypatch: pytest.MonkeyPatch, role: DatabaseRole
) -> None:
    """Construct lazy, bounded pools with vector support only where required."""
    from unittest.mock import Mock

    from pgvector.psycopg import register_vector

    pool = Mock()
    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.postgres.ConnectionPool", pool)
    # A password-free synthetic DSN avoids network calls and credential fixtures.
    dsn = "host=localhost dbname=synthetic_test"
    monkeypatch.setenv(role.value, dsn)
    connector = PostgresConnector(role, max_connections=2)
    pool.assert_called_once_with(
        dsn,
        min_size=1,
        max_size=2,
        timeout=5,
        max_waiting=2,
        open=False,
        kwargs={"autocommit": True, "connect_timeout": 5, "gssencmode": "disable"},
        configure=register_vector
        if role in (DatabaseRole.INGESTION, DatabaseRole.RETRIEVAL)
        else None,
    )
    assert connector.pool is pool.return_value
    assert connector.role == role
