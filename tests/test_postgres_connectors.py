"""Run the integration checks against a provisioned pgvector test database."""

import os
from uuid import uuid4

import pytest

from hr_intelligence_platform.adapters.postgres import DatabaseRole, PostgresConnector


@pytest.mark.parametrize("role", DatabaseRole)
def test_missing_role_configuration(monkeypatch, role):
    monkeypatch.delenv(role.value, raising=False)
    with pytest.raises(ValueError, match=role.value):
        PostgresConnector(role)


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
            assert not conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
    finally:
        connector.pool.close()
