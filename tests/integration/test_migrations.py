"""Live checks using disposable databases on an explicitly approved test server.

MIGRATION_TEST_DATABASE_URL must reference an isolated administrative test server.
Each test creates and drops ONLY its own randomly named database. No .env is read.
"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
from threading import Event
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from hr_intelligence_platform.backend.adapters.migrations import (
    MIGRATION_LOCK, MigrationError, apply_migrations,
)

pytestmark = pytest.mark.integration
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
PDF = b"%PDF-synthetic-only"


@pytest.fixture
def database():
    """Create a fresh test-owned database; never use an application database."""
    if os.getenv("HR_RUN_MIGRATION_TESTS") != "1":
        pytest.skip("Set HR_RUN_MIGRATION_TESTS=1 on an isolated PostgreSQL test server")
    dsn = os.getenv("MIGRATION_TEST_DATABASE_URL")
    if not dsn:
        pytest.fail("Missing MIGRATION_TEST_DATABASE_URL", pytrace=False)
    name = "dev81_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        test_dsn = make_conninfo(dsn, dbname=name)
        try:
            with psycopg.connect(test_dsn, autocommit=True, connect_timeout=5) as conn:
                conn.execute("CREATE EXTENSION vector WITH SCHEMA public")
                yield conn, test_dsn
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def installed(database):
    """Apply the actual repository migration before testing schema behavior."""
    conn, dsn = database
    assert apply_migrations(conn, MIGRATIONS) == (1,)
    return conn, dsn


def seed(conn, *, tenant=None, profile=None):
    """Insert synthetic source records through the test administrator only."""
    tenant, profile = tenant or uuid4(), profile or uuid4()
    document, version = uuid4(), uuid4()
    conn.execute(
        "INSERT INTO app.indexing_profiles VALUES (%s, %s, 'synthetic', 3, 'v1') "
        "ON CONFLICT DO NOTHING", (tenant, profile),
    )
    conn.execute("INSERT INTO app.documents (tenant_id, document_id, title) VALUES (%s,%s,%s)",
                 (tenant, document, "Synthetic policy"))
    conn.execute(
        "INSERT INTO app.document_versions "
        "(tenant_id, document_id, version_id, content_hash, pdf_bytes, profile_id, uploader_id) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (tenant, document, version, sha256(PDF).digest(), PDF, profile, uuid4()),
    )
    return tenant, document, version, profile


def test_fresh_install_repeat_and_ledger(installed) -> None:
    """The first install creates the planned tables; subsequent runs do nothing."""
    conn, _ = installed
    assert apply_migrations(conn, MIGRATIONS) == ()
    assert conn.execute("SELECT revision FROM migration_control.schema_revisions").fetchall() == [(1,)]
    assert conn.execute(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname IN ('app','search') AND c.relkind='r' "
        "AND c.relrowsecurity AND c.relforcerowsecurity"
    ).fetchone() == (8,)
    assert conn.execute("SELECT to_regnamespace('reporting') IS NOT NULL").fetchone() == (True,)


def test_concurrent_initial_install(database) -> None:
    """Two fresh installers serialize bootstrap and only one applies revision 1."""
    _, dsn = database
    with ThreadPoolExecutor(max_workers=2) as pool:
        def run():
            with psycopg.connect(dsn, autocommit=True) as conn:
                return apply_migrations(conn, MIGRATIONS)
        results = list(pool.map(lambda _: run(), range(2)))
    assert sorted(results, key=len) == [(), (1,)]


def test_lock_blocks_until_holder_commits(database) -> None:
    """A competing migration cannot read/bootstrap the ledger while the lock is held."""
    conn, dsn = database
    started = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
            def run():
                with psycopg.connect(dsn, autocommit=True) as other:
                    started.set()
                    return apply_migrations(other, MIGRATIONS)
            future = pool.submit(run)
            assert started.wait(5)
            # Poll server state instead of relying on a timing-sensitive sleep.
            for _ in range(1000):
                if conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                    "AND NOT granted AND database=(SELECT oid FROM pg_database "
                    "WHERE datname=current_database()))"
                ).fetchone()[0]:
                    break
            else:
                pytest.fail("Competing installer did not wait on deployment lock")
            assert not future.done()
        assert future.result(timeout=10) == (1,)


def test_failed_migration_rolls_back_and_can_retry(database, tmp_path: Path) -> None:
    """A failed DDL batch leaves neither partial tables nor a successful ledger entry."""
    conn, _ = database
    path = tmp_path / "0001_first.sql"
    path.write_text("CREATE TABLE public.synthetic_rollback (id integer); SELECT 1 / 0;")
    with pytest.raises(MigrationError, match="rolled back"):
        apply_migrations(conn, tmp_path)
    assert conn.execute("SELECT to_regclass('public.synthetic_rollback')").fetchone() == (None,)
    assert conn.execute("SELECT to_regnamespace('migration_control')").fetchone() == (None,)
    path.write_text("CREATE TABLE public.synthetic_rollback (id integer);")
    assert apply_migrations(conn, tmp_path) == (1,)


def test_checksum_drift_missing_history_and_pending_failure(installed, tmp_path: Path) -> None:
    """Reject edited/missing revisions and roll back only the new deployment batch."""
    conn, _ = installed
    source = (MIGRATIONS / "0001_initial_schema.sql").read_bytes()
    first = tmp_path / "0001_initial_schema.sql"
    first.write_bytes(source + b"\n-- changed\n")
    with pytest.raises(MigrationError, match="history"):
        apply_migrations(conn, tmp_path)
    first.write_bytes(source)
    second = tmp_path / "0002_second.sql"
    second.write_text("SELECT 1 / 0;")
    with pytest.raises(MigrationError, match="rolled back"):
        apply_migrations(conn, tmp_path)
    assert conn.execute("SELECT count(*) FROM migration_control.schema_revisions").fetchone() == (1,)
    second.write_text("SELECT 2;")
    assert apply_migrations(conn, tmp_path) == (2,)
    with pytest.raises(MigrationError, match="history"):
        apply_migrations(conn, MIGRATIONS)


@pytest.mark.parametrize("target", ["acl", "version", "job", "active", "latest", "embedding", "chunk"])
def test_cross_tenant_references_fail(installed, target: str) -> None:
    """Every dependent surface rejects another tenant's parent identifiers."""
    conn, _ = installed
    tenant, document, version, profile = seed(conn)
    other, other_doc, _, other_profile = seed(conn)
    embedding = uuid4()
    conn.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[1,2,3]')",
                 (tenant, embedding, profile, bytes(32)))
    queries = {
        "acl": ("INSERT INTO app.document_acl "
                "(tenant_id,document_id,subject_kind,subject_id,permission) "
                "VALUES (%s,%s,'principal',%s,'read')", (other, document, uuid4())),
        "version": ("INSERT INTO app.document_versions "
                    "(tenant_id,document_id,version_id,content_hash,pdf_bytes,profile_id,uploader_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (other, document, uuid4(), sha256(PDF).digest(), PDF, other_profile, uuid4())),
        "job": ("INSERT INTO app.ingest_jobs (tenant_id,job_id,document_id,version_id) "
                "VALUES (%s,%s,%s,%s)", (other, uuid4(), other_doc, version)),
        "active": ("UPDATE app.documents SET active_version_id=%s WHERE tenant_id=%s",
                   (version, other)),
        "latest": ("UPDATE app.documents SET latest_requested_version_id=%s WHERE tenant_id=%s",
                   (version, other)),
        "embedding": ("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[1,2,3]')",
                      (other, uuid4(), profile, bytes(32))),
        "chunk": ("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,1,0,'synthetic',%s)",
                  (other, other_doc, version, uuid4(), other_profile, embedding)),
    }
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(*queries[target])


def test_deduplication_and_page_constraints(installed) -> None:
    """Duplicate content/profile, jobs and chunk positions cannot silently accumulate."""
    conn, _ = installed
    tenant, document, version, profile = seed(conn)
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(
            "INSERT INTO app.document_versions "
            "(tenant_id,document_id,version_id,content_hash,pdf_bytes,profile_id,uploader_id) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (tenant, document, uuid4(), sha256(PDF).digest(), PDF, profile, uuid4()),
        )
    conn.execute("INSERT INTO app.ingest_jobs (tenant_id,job_id,document_id,version_id) "
                 "VALUES (%s,%s,%s,%s)", (tenant, uuid4(), document, version))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO app.ingest_jobs (tenant_id,job_id,document_id,version_id) "
                     "VALUES (%s,%s,%s,%s)", (tenant, uuid4(), document, version))
    embedding = uuid4()
    conn.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[1,2,3]')",
                 (tenant, embedding, profile, bytes(32)))
    for page, ordinal, error in [(1, 0, None), (1, 0, psycopg.errors.UniqueViolation),
                                  (0, 1, psycopg.errors.CheckViolation),
                                  (1, -1, psycopg.errors.CheckViolation)]:
        args = (tenant, document, version, uuid4(), profile, page, ordinal, embedding)
        if error:
            with pytest.raises(error):
                conn.execute("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,%s,%s,'text',%s)", args)
        else:
            conn.execute("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,%s,%s,'text',%s)", args)


def test_embedding_dimension_cache_and_profile_constraints(installed) -> None:
    """Vectors cannot cross profile generations or disagree with profile dimensions."""
    conn, _ = installed
    tenant, document, version, profile = seed(conn)
    other_profile, embedding = uuid4(), uuid4()
    conn.execute("INSERT INTO app.indexing_profiles VALUES (%s,%s,'synthetic',3,'v2')",
                 (tenant, other_profile))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[1,2]')",
                     (tenant, uuid4(), profile, bytes(32)))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,2,%s,'[1,2]')",
                     (tenant, uuid4(), profile, bytes(32)))
    conn.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[1,2,3]')",
                 (tenant, embedding, other_profile, bytes(32)))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[3,2,1]')",
                     (tenant, uuid4(), other_profile, bytes(32)))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,1,0,'text',%s)",
                     (tenant, document, version, uuid4(), profile, embedding))


@pytest.mark.parametrize("statement", [
    "UPDATE app.audit_events SET outcome='failed'",
    "DELETE FROM app.audit_events",
    "TRUNCATE app.audit_events",
    "UPDATE app.indexing_profiles SET dimensions=4",
    "UPDATE app.document_versions SET uploader_id=gen_random_uuid()",
])
def test_immutable_data_and_audit(installed, statement: str) -> None:
    """Audit mutation and source/profile rewriting fail with generic messages."""
    conn, _ = installed
    seed(conn)
    conn.execute("INSERT INTO app.audit_events "
                 "(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms) "
                 "VALUES (%s,%s,%s,%s,'upload','allowed',1)", tuple(uuid4() for _ in range(4)))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(statement)


def test_invalid_pdf_coverage_and_job_state(installed) -> None:
    """Reject fake/oversized PDF sources, false hashes, invalid coverage and leases."""
    conn, _ = installed
    tenant, document, version, profile = seed(conn)
    for pdf, digest in [(b"not PDF", sha256(b"not PDF").digest()),
                        (PDF, bytes(32)), (b"%PDF-" + bytes(10485760), bytes(32))]:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO app.document_versions "
                         "(tenant_id,document_id,version_id,content_hash,pdf_bytes,profile_id,uploader_id) "
                         "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                         (tenant, document, uuid4(), digest, pdf, profile, uuid4()))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE app.document_versions SET page_count=1, extracted_pages=ARRAY[2]")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO app.ingest_jobs (tenant_id,job_id,document_id,version_id,state) "
                     "VALUES (%s,%s,%s,%s,'running')", (tenant, uuid4(), document, version))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO app.ingest_jobs (tenant_id,job_id,document_id,version_id,state) "
                     "VALUES (%s,%s,%s,%s,'failed')", (tenant, uuid4(), document, version))


def test_runtime_default_deny_even_with_accidental_table_grants(installed) -> None:
    """Missing, wrong, malicious and revoked scope never grants provisional access."""
    conn, _ = installed
    tenant, document, _, _ = seed(conn)
    principal = uuid4()
    embedding = uuid4()
    profile, version = conn.execute(
        "SELECT profile_id, version_id FROM app.document_versions WHERE tenant_id=%s", (tenant,)
    ).fetchone()
    conn.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[1,2,3]')",
                 (tenant, embedding, profile, bytes(32)))
    conn.execute("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,1,0,'text',%s)",
                 (tenant, document, version, uuid4(), profile, embedding))
    conn.execute("INSERT INTO app.document_acl "
                 "(tenant_id,document_id,subject_kind,subject_id,permission,revoked_at) "
                 "VALUES (%s,%s,'principal',%s,'read',clock_timestamp())",
                 (tenant, document, principal))
    role = sql.Identifier("dev81_" + uuid4().hex)
    conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOSUPERUSER NOBYPASSRLS").format(role))
    try:
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA app, search TO {}").format(role))
        conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
                             "IN SCHEMA app, search TO {}").format(role))
        for scope in [None, str(tenant), str(uuid4()), "'; DROP SCHEMA app CASCADE; --"]:
            with conn.transaction():
                conn.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
                if scope:
                    conn.execute("SELECT set_config('app.tenant_id',%s,true), "
                                 "set_config('app.principal_id',%s,true)", (scope, str(principal)))
                assert conn.execute("SELECT * FROM app.documents").fetchall() == []
                assert conn.execute("SELECT * FROM search.chunks").fetchall() == []
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        conn.execute("INSERT INTO app.documents (tenant_id,document_id,title) "
                                     "VALUES (%s,%s,'synthetic')", (tenant, uuid4()))
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        conn.execute("SELECT * FROM migration_control.schema_revisions")
        conn.execute(sql.SQL("DROP OWNED BY {}").format(role))
    finally:
        conn.execute(sql.SQL("DROP ROLE {}").format(role))


def test_version_pointers_and_embedding_scope(installed) -> None:
    """Same-tenant wrong-document pointers and foreign-tenant embeddings fail too."""
    conn, _ = installed
    tenant, document, version, profile = seed(conn)
    _, second_document, _, _ = seed(conn, tenant=tenant, profile=profile)
    other, _, _, other_profile = seed(conn)
    foreign_embedding = uuid4()
    conn.execute("INSERT INTO search.embeddings VALUES (%s,%s,%s,3,%s,'[1,2,3]')",
                 (other, foreign_embedding, other_profile, bytes(32)))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("UPDATE app.documents SET active_version_id=%s "
                     "WHERE tenant_id=%s AND document_id=%s", (version, tenant, second_document))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,1,0,'text',%s)",
                     (tenant, document, version, uuid4(), profile, foreign_embedding))
    conn.execute("UPDATE app.documents SET active_version_id=%s, latest_requested_version_id=%s "
                 "WHERE tenant_id=%s AND document_id=%s", (version, version, tenant, document))


def test_function_execution_and_future_defaults_are_private(installed) -> None:
    """Neither current nor future deployment-created functions grant public EXECUTE."""
    conn, _ = installed
    conn.execute("CREATE FUNCTION app.synthetic_default_check() RETURNS integer "
                 "LANGUAGE sql SET search_path=pg_catalog AS 'SELECT 1'")
    # PUBLIC is the ACL grantee OID 0, not a login accepted by has_function_privilege.
    assert conn.execute(
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace, "
        "LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
        "WHERE n.nspname='app' AND a.grantee=0 AND a.privilege_type='EXECUTE'"
    ).fetchone() == (0,)
