"""DEV-82 authorization checks through actual, separate authenticated logins.

Only synthetic records are used. Runtime DSNs and the deployment-role DSN must
be supplied privately for an isolated PostgreSQL server; no .env file is read.
"""

from contextlib import contextmanager
from collections.abc import Iterator
from hashlib import sha256
import os
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from conftest import PrivateDsn

from hr_intelligence_platform.backend.adapters.migrations import apply_migrations
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole, PostgresConnector

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
ROLES = ("hr_app", "hr_ingest", "hr_retrieval", "hr_reporting")
ROLE_SETTINGS = {
    "hr_app": DatabaseRole.APPLICATION,
    "hr_ingest": DatabaseRole.INGESTION,
    "hr_retrieval": DatabaseRole.RETRIEVAL,
    "hr_reporting": DatabaseRole.REPORTING,
}
DatabaseFixture = tuple[psycopg.Connection, str]
AuthorizationFixture = tuple[psycopg.Connection, UUID, UUID, UUID, UUID]


def private_dsn(setting: str, database_name: str) -> str:
    """Retarget an explicitly supplied test login to a test-owned database."""
    value = os.getenv(setting)
    if not value:
        pytest.fail(f"Missing test configuration: {setting}", pytrace=False)
    return PrivateDsn(make_conninfo(value, dbname=database_name))


def seed(admin: psycopg.Connection, tenant: UUID, principal: UUID, *,
         permission: str = "read", active: bool = True, deleted: bool = False) -> UUID:
    """Create one synthetic document, version, job and cached passage as test DBA."""
    document, version, profile, embedding, chunk, job = (uuid4() for _ in range(6))
    pdf = b"%PDF-synthetic-authorization"
    admin.execute("INSERT INTO app.indexing_profiles VALUES (%s,%s,'synthetic',3,'v1') "
                  "ON CONFLICT DO NOTHING",
                  (tenant, profile))
    profile = admin.execute("SELECT profile_id FROM app.indexing_profiles "
                            "WHERE tenant_id=%s AND model='synthetic' AND chunker_version='v1'",
                            (tenant,)).fetchone()[0]
    admin.execute("INSERT INTO app.documents (tenant_id,document_id,title) "
                  "VALUES (%s,%s,'Synthetic policy')", (tenant, document))
    admin.execute("INSERT INTO app.document_versions "
                  "(tenant_id,document_id,version_id,content_hash,pdf_bytes,profile_id,uploader_id) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                  (tenant, document, version, sha256(pdf).digest(), pdf, profile, principal))
    admin.execute("INSERT INTO app.document_acl "
                  "(tenant_id,document_id,subject_kind,subject_id,permission) "
                  "VALUES (%s,%s,'principal',%s,%s)", (tenant, document, principal, permission))
    admin.execute("INSERT INTO app.ingest_jobs (tenant_id,job_id,document_id,version_id) "
                  "VALUES (%s,%s,%s,%s)", (tenant, job, document, version))
    admin.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[1,2,3]')",
                  (tenant, embedding, profile, sha256(document.bytes).digest()))
    admin.execute("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,1,0,'Synthetic passage',%s)",
                  (tenant, document, version, chunk, profile, embedding))
    if active:
        admin.execute("UPDATE app.documents SET active_version_id=%s WHERE document_id=%s",
                      (version, document))
    if deleted:
        admin.execute("UPDATE app.documents SET deleted_at=clock_timestamp() WHERE document_id=%s",
                      (document,))
    return document


@pytest.fixture
def authorized(database: DatabaseFixture, monkeypatch: pytest.MonkeyPatch) -> AuthorizationFixture:
    """Install as the real non-bypass migration identity and seed two tenants."""
    admin, admin_dsn = database
    dbname = conninfo_to_dict(admin_dsn)["dbname"]
    migration_dsn = private_dsn("MIGRATION_ROLE_TEST_DATABASE_URL", dbname)
    with psycopg.connect(migration_dsn, autocommit=True, connect_timeout=5) as deploy:
        assert deploy.execute("SELECT current_user").fetchone() == ("hr_migrator",)
        assert apply_migrations(deploy, ROOT / "migrations") == (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)
        # A reporting fixture defines a view boundary, not production HR semantics.
        deploy.execute("CREATE TABLE reporting.synthetic_source "
                       "(tenant_id uuid, principal_id uuid, amount integer)")
        deploy.execute("ALTER TABLE reporting.synthetic_source ENABLE ROW LEVEL SECURITY")
        deploy.execute("ALTER TABLE reporting.synthetic_source FORCE ROW LEVEL SECURITY")
        deploy.execute("CREATE POLICY synthetic_scope ON reporting.synthetic_source "
                       "FOR SELECT TO hr_migrator USING "
                       "(tenant_id=app.scope_tenant() AND principal_id=app.scope_principal())")
        deploy.execute("CREATE VIEW reporting.synthetic_approved WITH (security_barrier=true) AS "
                       "SELECT sum(amount) AS total FROM reporting.synthetic_source")
        deploy.execute("GRANT SELECT ON reporting.synthetic_approved TO hr_reporting")
        deploy.execute("CREATE VIEW reporting.synthetic_unapproved AS SELECT 1 AS secret")
    tenant, other, principal, stranger = (uuid4() for _ in range(4))
    allowed = seed(admin, tenant, principal, permission="write")
    seed(admin, other, principal, permission="write")
    seed(admin, tenant, stranger, permission="write")
    seed(admin, tenant, principal, active=False)
    seed(admin, tenant, principal, deleted=True)
    read_only = seed(admin, tenant, principal)
    admin.execute("INSERT INTO reporting.synthetic_source VALUES (%s,%s,7),(%s,%s,999),(%s,%s,88)",
                  (tenant, principal, other, principal, tenant, stranger))
    for role, setting in ROLE_SETTINGS.items():
        monkeypatch.setenv(setting.value, private_dsn(setting.value, dbname))
    return admin, tenant, principal, allowed, read_only


@contextmanager
def login(role: str) -> Iterator[PostgresConnector]:
    """Open the existing connector under its actual least-privilege runtime login."""
    connector = PostgresConnector(ROLE_SETTINGS[role], max_connections=1)
    connector.pool.open(wait=True, timeout=5)
    try:
        with connector.pool.connection() as conn:
            assert conn.execute("SELECT current_user, session_user").fetchone() == (role, role)
        yield connector
    finally:
        connector.pool.close()


@pytest.mark.parametrize("role", ROLES)
def test_actual_logins_are_scoped_and_revocation_is_immediate(
    authorized: AuthorizationFixture, role: str,
) -> None:
    """Each data surface excludes foreign tenants, strangers and revoked documents."""
    admin, tenant, principal, allowed, _ = authorized
    with login(role) as connector:
        with connector.transaction(tenant, principal) as conn:
            if role == "hr_reporting":
                assert conn.execute("SELECT total FROM reporting.synthetic_approved").fetchone() == (7,)
            else:
                expected = 0 if role == "hr_ingest" else 3
                assert conn.execute("SELECT count(*) FROM app.documents").fetchone() == (expected,)
                if role == "hr_retrieval":
                    assert conn.execute("SELECT count(*) FROM search.chunks").fetchone() == (2,)
                    assert conn.execute("SELECT count(*) FROM search.embeddings").fetchone() == (2,)
        admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() "
                      "WHERE tenant_id=%s AND subject_id=%s", (tenant, principal))
        with connector.transaction(tenant, principal) as conn:
            if role == "hr_reporting":
                # Reporting has no document grants, even before revocation.
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("SELECT * FROM app.documents")
            else:
                assert conn.execute("SELECT document_id FROM app.documents").fetchall() == []
                for relation in ("app.indexing_profiles", "search.chunks", "search.embeddings"):
                    if role == "hr_app" and relation.startswith("search"):
                        continue
                    assert conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
                        sql.Identifier(*relation.split(".")))).fetchone() == (0,)
                if role != "hr_retrieval":
                    assert conn.execute("SELECT version_id FROM app.document_versions").fetchall() == []
                    assert conn.execute("SELECT job_id FROM app.ingest_jobs").fetchall() == []


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("scope", ["missing", "missing_tenant", "missing_principal", "wrong_tenant",
                                  "wrong_principal", "malicious", "empty"])
def test_untrusted_or_missing_scope_fails_closed(
    authorized: AuthorizationFixture, role: str, scope: str,
) -> None:
    """Invalid UUIDs and injection strings grant no rows and never become SQL."""
    _, tenant, principal, _, _ = authorized
    with login(role) as connector, connector.pool.connection() as conn, conn.transaction():
        if scope != "missing":
            tenant_value = str(uuid4()) if scope == "wrong_tenant" else str(tenant)
            principal_value = str(uuid4()) if scope == "wrong_principal" else str(principal)
            if scope == "malicious":
                tenant_value = "'; DROP SCHEMA app CASCADE; --"
                principal_value = "not-a-uuid"
            if scope == "empty":
                tenant_value = principal_value = ""
            if scope == "missing_tenant":
                tenant_value = ""
            if scope == "missing_principal":
                principal_value = ""
            conn.execute("SELECT set_config('app.tenant_id',%s,true), "
                         "set_config('app.principal_id',%s,true)", (tenant_value, principal_value))
        if role == "hr_reporting":
            assert conn.execute("SELECT total FROM reporting.synthetic_approved").fetchone() == (None,)
        else:
            assert conn.execute("SELECT document_id FROM app.documents").fetchall() == []
        assert conn.execute("SELECT to_regnamespace('app') IS NOT NULL").fetchone() == (True,)


@pytest.mark.parametrize("role", ROLES)
def test_runtime_privileges_cannot_escalate_or_mutate(
    authorized: AuthorizationFixture, role: str,
) -> None:
    """Runtime identities cannot grant ACLs, own objects, alter policies or write sources."""
    admin, tenant, principal, _, _ = authorized
    assert admin.execute(
        "SELECT rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication "
        "FROM pg_roles WHERE rolname=%s", (role,)
    ).fetchone() == (False,) * 5
    assert admin.execute("SELECT count(*) FROM pg_auth_members WHERE member="
                         "(SELECT oid FROM pg_roles WHERE rolname=%s)", (role,)).fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM pg_class WHERE relowner="
                         "(SELECT oid FROM pg_roles WHERE rolname=%s)", (role,)).fetchone() == (0,)
    attempts = [
        "SET ROLE hr_migrator",
        "CREATE SCHEMA attacker",
        "CREATE TEMP TABLE attacker (id integer)",
        "CREATE TABLE public.attacker (id integer)",
        "CREATE FUNCTION app.attacker() RETURNS integer LANGUAGE sql AS 'SELECT 1'",
        "ALTER TABLE app.documents DISABLE ROW LEVEL SECURITY",
        "UPDATE app.document_acl SET revoked_at=NULL",
        "UPDATE app.documents SET active_version_id=NULL",
        "UPDATE app.ingest_jobs SET lease_token=gen_random_uuid()",
        "UPDATE app.audit_events SET outcome='allowed'",
        "DELETE FROM app.audit_events",
        "TRUNCATE app.audit_events",
        "SELECT * FROM app.audit_events",
        "SELECT * FROM migration_control.schema_revisions",
        "SELECT * FROM reporting.synthetic_source",
        "SELECT * FROM reporting.synthetic_unapproved",
    ]
    with login(role) as connector:
        for statement in attempts:
            # Use an ordinary transaction: privileges must hold independently of
            # the connector's additional read-only transaction protection.
            with connector.pool.connection() as conn, conn.transaction():
                conn.execute("SELECT set_config('app.tenant_id',%s,true), "
                             "set_config('app.principal_id',%s,true)", (str(tenant), str(principal)))
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        conn.execute(statement)


@pytest.mark.parametrize("role", ROLES)
def test_audit_append_is_scoped_and_pool_scope_resets(
    authorized: AuthorizationFixture, role: str,
) -> None:
    """Audit accepts the trusted scope only; errors contain no record contents."""
    _, tenant, principal, _, _ = authorized
    statement = ("INSERT INTO app.audit_events "
                 "(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms) "
                 "VALUES (%s,%s,%s,%s,'access','allowed',1)")
    with login(role) as connector:
        # Read-only connectors intentionally cannot write audits in their read
        # transaction; test the database INSERT grant on a separate transaction.
        with connector.pool.connection() as conn, conn.transaction():
            conn.execute("SELECT set_config('app.tenant_id',%s,true), "
                         "set_config('app.principal_id',%s,true)", (str(tenant), str(principal)))
            conn.execute(statement, (tenant, uuid4(), uuid4(), principal))
            for denied_tenant, denied_actor in [(uuid4(), principal), (tenant, uuid4())]:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        conn.execute(statement, (denied_tenant, uuid4(), uuid4(), denied_actor))
        with pytest.raises(RuntimeError, match="synthetic rollback"):
            with connector.transaction(tenant, principal):
                raise RuntimeError("synthetic rollback")
        with connector.pool.connection() as conn:
            assert not conn.execute("SELECT current_setting('app.tenant_id',true)").fetchone()[0]
            assert not conn.execute("SELECT current_setting('app.principal_id',true)").fetchone()[0]


def test_readers_never_receive_original_pdf_or_unauthorized_cache(
    authorized: AuthorizationFixture,
) -> None:
    """Read-only ACLs cannot authorize ingestion; app/retrieval cannot read raw PDF bytes."""
    _, tenant, principal, _, read_only = authorized
    for role in ("hr_app", "hr_retrieval"):
        with login(role) as connector, connector.transaction(tenant, principal) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT pdf_bytes FROM app.document_versions")
    with login("hr_ingest") as connector, connector.transaction(tenant, principal) as conn:
        assert conn.execute("SELECT document_id FROM app.documents WHERE document_id=%s",
                            (read_only,)).fetchall() == []


def test_helpers_future_objects_and_ownership_remain_private(
    authorized: AuthorizationFixture,
) -> None:
    """Only reviewed readiness/document/ingestion routines gain scoped owner privileges."""
    admin, _, _, _, _ = authorized
    assert set(admin.execute("SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                             "WHERE n.nspname='app' AND p.prosecdef").fetchall()) == {
        ("schema_is_current",), ("submit_pdf",), ("soft_delete_document",), ("indexed_chunk_count",),
        ("lease_allows",), ("lock_lease",), ("claim_job",), ("renew_job",),
        ("stage_job",), ("publish_job",), ("fail_job",),
        ("ingestion_source",), ("ingestion_cache",), ("ingestion_coverage",),
        ("retire_unreferenced_versions",), ("purge_retained",),
    }
    assert admin.execute(
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace, "
        "LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a "
        "WHERE n.nspname='app' AND a.grantee=0 AND a.privilege_type='EXECUTE'"
    ).fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                         "WHERE n.nspname IN ('app','search') AND c.relkind='r' "
                         "AND (NOT c.relrowsecurity OR NOT c.relforcerowsecurity)").fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                         "WHERE n.nspname IN ('app','search','reporting','migration_control') "
                         "AND c.relowner<>(SELECT oid FROM pg_roles WHERE rolname='hr_migrator')"
                         ).fetchone() == (0,)
    dbname = admin.info.dbname
    with psycopg.connect(private_dsn("MIGRATION_ROLE_TEST_DATABASE_URL", dbname),
                         autocommit=True) as deploy:
        deploy.execute("CREATE FUNCTION app.synthetic_future() RETURNS integer "
                       "LANGUAGE sql SET search_path=pg_catalog AS 'SELECT 1'")
        deploy.execute("CREATE TABLE app.synthetic_future (id integer)")
    for role in ROLES:
        assert admin.execute("SELECT has_function_privilege(%s,'app.synthetic_future()','EXECUTE'), "
                             "has_table_privilege(%s,'app.synthetic_future','SELECT')",
                             (role, role)).fetchone() == (False, False)


@pytest.mark.parametrize("statement", [
    "ALTER ROLE hr_app BYPASSRLS",
    "ALTER ROLE hr_app SUPERUSER",
    "ALTER ROLE hr_app CREATEROLE",
    "GRANT hr_migrator TO hr_app",
    "ALTER TABLE app.documents OWNER TO hr_app",
])
def test_provisioning_rejects_existing_unsafe_roles(
    authorized: AuthorizationFixture, statement: str,
) -> None:
    """Provisioning refuses privileged/member/owner identities instead of reusing them."""
    admin, _, _, _, _ = authorized
    with admin.transaction(force_rollback=True):
        admin.execute(statement)
        with pytest.raises(psycopg.errors.RaiseException, match="database role"):
            with admin.transaction():
                admin.execute((ROOT / "docker/postgres/provision-roles.sql").read_text())


def test_unverified_groups_and_mid_transaction_revocation_deny_access(
    authorized: AuthorizationFixture, caplog: pytest.LogCaptureFixture,
) -> None:
    """A group-looking principal cannot gain access; revocation applies on the next read."""
    admin, tenant, principal, allowed, _ = authorized
    group = uuid4()
    admin.execute("INSERT INTO app.document_acl "
                  "(tenant_id,document_id,subject_kind,subject_id,permission) "
                  "VALUES (%s,%s,'group',%s,'read')", (tenant, allowed, group))
    with login("hr_retrieval") as connector:
        with connector.transaction(tenant, group) as conn:
            assert conn.execute("SELECT chunk_id FROM search.chunks").fetchall() == []
        with connector.transaction(tenant, principal) as conn:
            assert conn.execute("SELECT count(*) FROM search.chunks").fetchone() == (2,)
            admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() "
                          "WHERE tenant_id=%s AND subject_id=%s", (tenant, principal))
            assert conn.execute("SELECT chunk_id FROM search.chunks").fetchall() == []
            assert conn.execute("SELECT embedding_id FROM search.embeddings").fetchall() == []
    assert "Synthetic passage" not in caplog.text
    assert "password=" not in caplog.text


def test_test_connection_diagnostics_are_private(database: DatabaseFixture) -> None:
    """Pytest fixture representations never include the database connection string."""
    _, dsn = database
    assert repr(dsn) == "<private test connection>"
    assert "password=" not in repr(database)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("outcome", ["commit", "application_error", "database_error"])
def test_reused_connection_clears_both_scope_settings(
    authorized: AuthorizationFixture, role: str, outcome: str,
) -> None:
    """The same physical connection serves alternating scopes without identity leaks."""
    _, tenant, principal, _, _ = authorized
    with login(role) as connector:
        backend = None
        for scoped_tenant, scoped_principal in (
            (tenant, principal), (uuid4(), uuid4()), (tenant, principal),
        ):
            def exercise() -> None:
                nonlocal backend
                with connector.transaction(scoped_tenant, scoped_principal) as conn:
                    row = conn.execute(
                        "SELECT pg_backend_pid(), current_setting('app.tenant_id'), "
                        "current_setting('app.principal_id')"
                    ).fetchone()
                    if backend is None:
                        backend = row[0]
                    assert row == (backend, str(scoped_tenant), str(scoped_principal))
                    if outcome == "application_error":
                        raise RuntimeError("synthetic rollback")
                    if outcome == "database_error":
                        conn.execute("SELECT 1 / 0")

            if outcome == "commit":
                exercise()
            else:
                error = RuntimeError if outcome == "application_error" else psycopg.errors.DivisionByZero
                with pytest.raises(error):
                    exercise()
            with connector.pool.connection() as conn:
                assert conn.execute(
                    "SELECT pg_backend_pid(), nullif(current_setting('app.tenant_id',true), ''), "
                    "nullif(current_setting('app.principal_id',true), '')"
                ).fetchone() == (backend, None, None)
                if role == "hr_reporting":
                    assert conn.execute("SELECT total FROM reporting.synthetic_approved").fetchone() == (None,)
                else:
                    assert conn.execute("SELECT document_id FROM app.documents").fetchall() == []
