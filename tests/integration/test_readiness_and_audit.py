"""DEV-85 checks through actual non-owner logins on a disposable database."""

from contextlib import ExitStack
from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient
import psycopg
import pytest

from test_authorization import authorized, login, ROLES
from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.readiness import PostgresReadiness, REQUIRED_SCHEMA_REVISION
from hr_intelligence_platform.backend.domain.audit import AuditEvent
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.main import ApiDependencies, create_app

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("role", ROLES)
def test_each_runtime_login_can_probe_but_not_read_ledger(authorized, role):
    """The metadata routine grants no direct deployment-history or tenant access."""
    with login(role) as connector:
        PostgresReadiness((connector,)).check()
        with connector.pool.connection() as conn:
            assert conn.execute("SELECT app.schema_is_current(%s)", (REQUIRED_SCHEMA_REVISION,)).fetchone() == (True,)
            assert conn.execute("SELECT app.schema_is_current(%s)", (REQUIRED_SCHEMA_REVISION - 1,)).fetchone() == (False,)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM migration_control.schema_revisions")
            if role != "hr_reporting":
                assert conn.execute("SELECT count(*) FROM app.documents").fetchone() == (0,)


@pytest.mark.parametrize("failure", ["stale", "newer", "missing_function", "missing_vector"])
def test_http_readiness_checks_live_database_and_keeps_liveness(authorized, failure, caplog):
    """Readiness reflects changing dependencies; no private database error is exposed."""
    admin, *_ = authorized
    # Exercise the real entry-point wiring, including all three process pools.
    dependencies = ApiDependencies(Mock(), Mock(), Mock(), Mock())
    with TestClient(create_app(lambda *_: dependencies)) as client:
        assert client.get("/ready").status_code == 200
        if failure == "stale":
            admin.execute("DELETE FROM migration_control.schema_revisions WHERE revision=%s", (REQUIRED_SCHEMA_REVISION,))
        elif failure == "newer":
            admin.execute("INSERT INTO migration_control.schema_revisions (revision,name,checksum) "
                          "VALUES (%s,'synthetic_future.sql',%s)", (REQUIRED_SCHEMA_REVISION + 1, "0" * 64))
        elif failure == "missing_function":
            admin.execute("DROP FUNCTION app.schema_is_current(integer)")
        elif failure == "missing_vector":
            admin.execute("DROP EXTENSION vector CASCADE")
        response = client.get("/ready")
        assert response.status_code == 503
        assert response.json() == {"message": "Provider unavailable",
                                   "correlation_id": response.headers["x-correlation-id"]}
        assert client.get("/health").json() == {"status": "ok"}
        assert "schema_revisions" not in response.text + caplog.text


def test_closed_database_connection_recovers_from_pool(authorized):
    """A terminated backend yields safe unready, then a subsequent probe recovers."""
    admin, *_ = authorized
    with login("hr_app") as connector:
        with connector.pool.connection() as conn:
            pid = conn.info.backend_pid
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        with pytest.raises(ProviderUnavailable):
            PostgresReadiness((connector,)).check()
        PostgresReadiness((connector,)).check()


@pytest.mark.parametrize("action,outcome", [("access", "allowed"), ("upload", "failed"),
                                           ("delete", "allowed"), ("denied_access", "denied")])
def test_audit_writer_records_only_scoped_metadata(authorized, action, outcome):
    """Actual writes stay append-only and scoped, including denied/revoked access."""
    admin, tenant, principal, other_tenant, _ = authorized
    scope = TrustedScope(tenant_id=tenant, principal_id=principal)
    admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE tenant_id=%s", (tenant,))
    evidence = (uuid4(),)
    event = AuditEvent(correlation_id=uuid4(), action=action, outcome=outcome,
                       latency_ms=2, evidence_ids=evidence)
    with login("hr_app") as connector:
        writer = PostgresAuditWriter(connector)
        writer.append(scope, event)
        with connector.pool.connection() as conn:
            assert conn.execute("SELECT nullif(current_setting('app.tenant_id',true),'')").fetchone() == (None,)
            for statement in ("SELECT * FROM app.audit_events", "DELETE FROM app.audit_events",
                              "UPDATE app.audit_events SET outcome='allowed'", "TRUNCATE app.audit_events"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(statement)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO app.audit_events "
                             "(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms) "
                             "VALUES (%s,%s,%s,%s,'access','allowed',0)",
                             (tenant, uuid4(), uuid4(), principal))
        with connector.transaction(tenant, principal) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO app.audit_events "
                             "(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms) "
                             "VALUES (%s,%s,%s,%s,'access','allowed',0)",
                             (other_tenant, uuid4(), uuid4(), principal))
    assert admin.execute("SELECT tenant_id,actor_ref,action,outcome,latency_ms,evidence_ids "
                         "FROM app.audit_events WHERE run_id=%s", (event.correlation_id,)).fetchall() == [
                             (tenant, principal, action, outcome, 2, list(evidence))]


def test_one_unavailable_required_pool_makes_http_unready(authorized):
    """A healthy application pool cannot hide a failed reporting pool."""
    with ExitStack() as stack:
        connectors = tuple(stack.enter_context(login(role)) for role in ("hr_app", "hr_retrieval", "hr_reporting"))
        with TestClient(create_app(readiness=PostgresReadiness(connectors))) as client:
            assert client.get("/ready").status_code == 200
            connectors[-1].pool.close()
            assert client.get("/ready").status_code == 503
            assert client.get("/health").status_code == 200
