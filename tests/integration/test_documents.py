"""DEV-86 atomicity and access checks through the actual application login."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from uuid import uuid4
from unittest.mock import Mock

from fastapi.testclient import TestClient
import psycopg
import pytest

from test_authorization import authorized, login, ROLES
from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.documents import PostgresDocumentStore
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.ingest import DocumentService
from hr_intelligence_platform.backend.domain.errors import InaccessibleObject, ProviderUnavailable
from hr_intelligence_platform.backend.domain.identity import Membership, TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile
from hr_intelligence_platform.backend.main import create_app

pytestmark = pytest.mark.integration
PDF = b"%PDF-synthetic-upload-only"
PROFILE = IndexingProfile(model="synthetic-dev86", dimensions=3, chunker_version="v1")


def scope_for(tenant, principal):
    return TrustedScope(tenant_id=tenant, principal_id=principal,
                        capabilities=frozenset({"documents:read", "documents:write"}))


def submit(store, scope, document_id=None, pdf=PDF, profile=PROFILE):
    return store.submit(scope, document_id, pdf, profile, correlation_id=uuid4())


def test_atomic_creation_revision_dedup_and_source_visibility(authorized):
    admin, tenant, principal, *_ = authorized
    scope = scope_for(tenant, principal)
    with login("hr_app") as connector:
        store = PostgresDocumentStore(connector)
        first = submit(store, scope)
        assert submit(store, scope, first.document_id) == first
        revised = submit(store, scope, first.document_id, PDF + b" revised")
        assert revised.document_id == first.document_id
        assert revised.version_id != first.version_id
        assert submit(store, scope, first.document_id) == first
        # A duplicate old revision must not overwrite the latest requested pointer.
        assert admin.execute("SELECT latest_requested_version_id,active_version_id,title "
                             "FROM app.documents WHERE document_id=%s", (first.document_id,)).fetchone() == (
                                 revised.version_id, None, "Uploaded PDF")
        assert admin.execute("SELECT pdf_bytes FROM app.document_versions WHERE version_id=%s",
                             (first.version_id,)).fetchone() == (PDF,)
        assert store.status(scope, first.job_id, correlation_id=uuid4()).state == "queued"
        with connector.transaction(tenant, principal) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT pdf_bytes FROM app.document_versions")
    assert admin.execute("SELECT count(*) FROM app.ingest_jobs WHERE document_id=%s",
                         (first.document_id,)).fetchone() == (2,)
    assert admin.execute("SELECT count(*) FROM app.audit_events WHERE tenant_id=%s AND action='upload'",
                         (tenant,)).fetchone() == (4,)


def test_concurrent_identical_revisions_resolve_to_one_job(authorized):
    admin, tenant, principal, document, *_ = authorized
    scope = scope_for(tenant, principal)
    def upload(_):
        with login("hr_app") as connector:
            return submit(PostgresDocumentStore(connector), scope, document)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(upload, range(4)))
    assert all(result == results[0] for result in results)
    assert admin.execute("SELECT count(*) FROM app.document_versions v "
                         "JOIN app.indexing_profiles p USING(tenant_id,profile_id) "
                         "WHERE v.document_id=%s AND p.model=%s", (document, PROFILE.model)).fetchone() == (1,)
    assert admin.execute("SELECT count(*) FROM app.ingest_jobs WHERE version_id=%s",
                         (results[0].version_id,)).fetchone() == (1,)


@pytest.mark.parametrize("failure", ["version", "job", "audit"])
def test_failure_rolls_back_all_document_records(authorized, failure):
    admin, tenant, principal, *_ = authorized
    # Reject late writes to prove bytes/metadata/job/audit cannot partially commit.
    admin.execute("CREATE FUNCTION app.synthetic_reject() RETURNS trigger LANGUAGE plpgsql AS "
                  "$$ BEGIN RAISE EXCEPTION 'synthetic private failure'; END $$")
    statements = {
        "version": "CREATE TRIGGER synthetic_reject BEFORE INSERT ON app.document_versions "
                   "FOR EACH ROW EXECUTE FUNCTION app.synthetic_reject()",
        "job": "CREATE TRIGGER synthetic_reject BEFORE INSERT ON app.ingest_jobs "
               "FOR EACH ROW EXECUTE FUNCTION app.synthetic_reject()",
        "audit": "CREATE TRIGGER synthetic_reject BEFORE INSERT ON app.audit_events "
                 "FOR EACH ROW EXECUTE FUNCTION app.synthetic_reject()",
    }
    admin.execute(statements[failure])
    counts = admin.execute("SELECT (SELECT count(*) FROM app.documents),"
                           "(SELECT count(*) FROM app.document_versions),"
                           "(SELECT count(*) FROM app.ingest_jobs),"
                           "(SELECT count(*) FROM app.indexing_profiles),"
                           "(SELECT count(*) FROM app.document_acl)").fetchone()
    with login("hr_app") as connector:
        with pytest.raises(ProviderUnavailable) as error:
            submit(PostgresDocumentStore(connector), scope_for(tenant, principal))
        assert "private" not in str(error.value)
    assert admin.execute("SELECT (SELECT count(*) FROM app.documents),"
                         "(SELECT count(*) FROM app.document_versions),"
                         "(SELECT count(*) FROM app.ingest_jobs),"
                         "(SELECT count(*) FROM app.indexing_profiles),"
                         "(SELECT count(*) FROM app.document_acl)").fetchone() == counts


@pytest.mark.parametrize("access", ["wrong_tenant", "stranger", "read_only", "revoked", "deleted"])
def test_status_revision_and_deletion_deny_inaccessible_objects(authorized, access):
    admin, tenant, principal, document, read_only = authorized
    if access == "read_only":
        document = read_only
    job = admin.execute("SELECT job_id FROM app.ingest_jobs WHERE document_id=%s", (document,)).fetchone()[0]
    scope = scope_for(tenant, principal)
    if access == "wrong_tenant":
        scope = scope_for(admin.execute("SELECT tenant_id FROM app.documents WHERE tenant_id<>%s LIMIT 1",
                                       (tenant,)).fetchone()[0], principal)
    elif access == "stranger":
        scope = scope_for(tenant, uuid4())
    elif access == "revoked":
        admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s", (document,))
    elif access == "deleted":
        admin.execute("UPDATE app.documents SET deleted_at=clock_timestamp() WHERE document_id=%s", (document,))
    with login("hr_app") as connector:
        store = PostgresDocumentStore(connector)
        if access == "read_only":
            assert store.status(scope, job, correlation_id=uuid4()).document_id == document
        else:
            with pytest.raises(InaccessibleObject):
                store.status(scope, job, correlation_id=uuid4())
        with pytest.raises(InaccessibleObject):
            submit(store, scope, document)
        with pytest.raises(InaccessibleObject):
            store.delete(scope, document, correlation_id=uuid4())


def test_soft_delete_removes_status_revision_count_and_retrieval_immediately(authorized):
    admin, tenant, principal, document, *_ = authorized
    version, job = admin.execute("SELECT version_id,job_id FROM app.ingest_jobs WHERE document_id=%s",
                                 (document,)).fetchone()
    scope = scope_for(tenant, principal)
    with login("hr_app") as connector:
        store = PostgresDocumentStore(connector)
        assert store.status(scope, job, correlation_id=uuid4()).indexed_chunks == 1
        store.delete(scope, document, correlation_id=uuid4())
        with pytest.raises(InaccessibleObject):
            store.status(scope, job, correlation_id=uuid4())
        with connector.transaction(tenant, principal) as conn:
            assert conn.execute("SELECT app.indexed_chunk_count(%s,%s)", (document, version)).fetchone() == (0,)
    with login("hr_retrieval") as connector, connector.transaction(tenant, principal) as conn:
        assert conn.execute("SELECT chunk_id FROM search.chunks WHERE document_id=%s", (document,)).fetchall() == []
    assert admin.execute("SELECT pdf_bytes FROM app.document_versions WHERE version_id=%s", (version,)).fetchone()
    assert admin.execute("SELECT count(*) FROM app.audit_events WHERE action='delete' "
                         "AND evidence_ids=%s", ([document],)).fetchone() == (1,)


@pytest.mark.parametrize("state,reason,expected", [("retry", "unavailable", "queued"),
                                                ("failed", "image_only", "failed"),
                                                ("complete", None, "complete"),
                                                ("superseded", None, "superseded")])
def test_status_reports_coverage_and_public_terminal_reason(authorized, state, reason, expected):
    admin, tenant, principal, document, *_ = authorized
    version, job = admin.execute("SELECT version_id,job_id FROM app.ingest_jobs WHERE document_id=%s",
                                 (document,)).fetchone()
    admin.execute("UPDATE app.ingest_jobs SET state=%s,failure_code=%s WHERE job_id=%s", (state, reason, job))
    admin.execute("UPDATE app.document_versions SET page_count=3,extracted_pages=ARRAY[1,3] "
                  "WHERE version_id=%s", (version,))
    with login("hr_app") as connector:
        result = PostgresDocumentStore(connector).status(scope_for(tenant, principal), job, correlation_id=uuid4())
    assert result.state == expected
    assert result.reason == (reason if state == "failed" else None)
    assert result.total_pages == 3 and result.extracted_pages == (1, 3)
    assert result.indexed_chunks == 1


@pytest.mark.parametrize("role", ROLES)
def test_raw_runtime_calls_cannot_bypass_scope_or_gain_document_writes(authorized, role):
    _, tenant, principal, document, *_ = authorized
    with login(role) as connector:
        with connector.pool.connection() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM app.submit_pdf(NULL,%s,'synthetic',3,'v1')", (PDF,))
        if role != "hr_app":
            with connector.transaction(tenant, principal) as conn:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("SELECT app.soft_delete_document(%s)", (document,))


def test_http_upload_status_and_delete_use_real_database(authorized):
    admin, tenant, principal, *_ = authorized
    scope = scope_for(tenant, principal)
    verifier, memberships, security_audit = Mock(), Mock(), Mock()
    verifier.verify.return_value = VerifiedIdentity(issuer="https://example.test", subject="synthetic")
    memberships.resolve.return_value = Membership(scope=scope, active=True)
    auth = AuthenticationService(verifier, memberships, security_audit)
    with login("hr_app") as connector:
        store = PostgresDocumentStore(connector)
        service = DocumentService(store, store, store, PostgresAuditWriter(connector), PROFILE)
        with TestClient(create_app(authentication=auth, documents=service)) as client:
            client.headers['Authorization'] = 'Bearer synthetic'
            response = client.post('/v1/documents', files={'file': ('../../synthetic.pdf', PDF)})
            assert response.status_code == 202
            ids = response.json()
            assert client.get('/v1/jobs/' + ids['job_id']).status_code == 200
            assert client.post('/v1/documents', files={'file': ('x', PDF)},
                               data={'document_id': ids['document_id']}).json() == ids
            memberships.resolve.return_value = Membership(scope=scope_for(uuid4(), principal), active=True)
            assert client.get('/v1/jobs/' + ids['job_id']).status_code == 404
            memberships.resolve.return_value = Membership(scope=scope, active=True)
            assert client.delete('/v1/documents/' + ids['document_id']).status_code == 204
            assert client.get('/v1/jobs/' + ids['job_id']).status_code == 404
    assert admin.execute("SELECT count(*) FROM app.audit_events WHERE action='denied_access'").fetchone() == (2,)


def test_failed_delete_audit_preserves_document_visibility(authorized):
    admin, tenant, principal, document, *_ = authorized
    admin.execute("CREATE FUNCTION app.synthetic_reject_audit() RETURNS trigger LANGUAGE plpgsql AS "
                  "$$ BEGIN RAISE EXCEPTION 'synthetic failure'; END $$")
    admin.execute("CREATE TRIGGER synthetic_reject_audit BEFORE INSERT ON app.audit_events "
                  "FOR EACH ROW EXECUTE FUNCTION app.synthetic_reject_audit()")
    with login("hr_app") as connector:
        with pytest.raises(ProviderUnavailable):
            PostgresDocumentStore(connector).delete(scope_for(tenant, principal), document,
                                                    correlation_id=uuid4())
    assert admin.execute("SELECT deleted_at FROM app.documents WHERE document_id=%s", (document,)).fetchone() == (None,)


def test_same_connection_rechecks_revocation_and_missing_status(authorized):
    admin, tenant, principal, document, *_ = authorized
    job = admin.execute("SELECT job_id FROM app.ingest_jobs WHERE document_id=%s", (document,)).fetchone()[0]
    scope = scope_for(tenant, principal)
    with login("hr_app") as connector:
        store = PostgresDocumentStore(connector)
        assert store.status(scope, job, correlation_id=uuid4()).job_id == job
        admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s", (document,))
        for identifier in (job, uuid4()):
            with pytest.raises(InaccessibleObject):
                store.status(scope, identifier, correlation_id=uuid4())
        with pytest.raises(InaccessibleObject):
            submit(store, scope, document)


def test_profiles_and_documents_are_distinct_deduplication_scopes(authorized):
    _, tenant, principal, *_ = authorized
    scope = scope_for(tenant, principal)
    with login("hr_app") as connector:
        store = PostgresDocumentStore(connector)
        first = submit(store, scope)
        separate = submit(store, scope)
        assert separate.document_id != first.document_id
        profile = PROFILE.model_copy(update={"chunker_version": "v2"})
        rebuilt = submit(store, scope, first.document_id, profile=profile)
        assert rebuilt.version_id != first.version_id
        assert submit(store, scope, first.document_id, profile=profile) == rebuilt


def test_upload_locks_current_acl_against_concurrent_revocation(authorized):
    admin, tenant, principal, document, *_ = authorized
    # A concurrent operation must wait for the DBA's revocation transaction,
    # then recheck the committed ACL instead of using stale permission state.
    scope = scope_for(tenant, principal)
    backend = Queue()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with admin.transaction():
            admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s", (document,))
            def upload():
                with login("hr_app") as connector:
                    with connector.pool.connection() as conn:
                        backend.put(conn.info.backend_pid)
                    return submit(PostgresDocumentStore(connector), scope, document)
            future = pool.submit(upload)
            pid = backend.get(timeout=5)
            for _ in range(1000):
                if admin.execute("SELECT EXISTS (SELECT 1 FROM pg_locks "
                                 "WHERE pid=%s AND NOT granted)", (pid,)).fetchone()[0]:
                    break
            else:
                pytest.fail("Upload did not wait for the concurrent ACL revocation")
            assert not future.done()
        with pytest.raises(InaccessibleObject):
            future.result(timeout=10)


def test_document_migration_rejects_superuser_owned_definers(database):
    """An accidental administrative deployment cannot create RLS-bypassing routines."""
    from pathlib import Path
    from hr_intelligence_platform.backend.adapters.migrations import apply_migrations, MigrationError

    admin, _ = database
    with pytest.raises(MigrationError):
        apply_migrations(admin, Path(__file__).resolve().parents[2] / "migrations")
    assert admin.execute("SELECT to_regnamespace('app')").fetchone() == (None,)
