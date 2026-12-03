"""DEV-90 publication races and physical retention through actual scoped logins."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from test_authorization import authorized, login, ROLES, seed
from test_documents import scope_for, submit
from test_jobs import CHUNKS
from hr_intelligence_platform.backend.adapters.documents import PostgresDocumentStore
from hr_intelligence_platform.backend.adapters.jobs import PostgresJobStore
from hr_intelligence_platform.backend.adapters.retention import PostgresRetentionStore
from hr_intelligence_platform.backend.adapters.migrations import apply_migrations
from hr_intelligence_platform.backend.domain.errors import LeaseLost, ProviderUnavailable
from hr_intelligence_platform.backend.domain.retention import RetentionPolicy

pytestmark = pytest.mark.integration
POLICY = RetentionPolicy(days=30, batch_size=10)
SERVICE_ACTOR = '00000000-0000-0000-0000-000000000090'


def purge(policy=POLICY):
    with login('hr_ingest') as connector:
        return PostgresRetentionStore(connector).purge(policy)


def revision(tenant, principal, document, pdf):
    with login('hr_app') as connector:
        return submit(PostgresDocumentStore(connector), scope_for(tenant, principal), document, pdf=pdf)


def publish_next():
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        lease = jobs.claim()
        assert lease is not None
        jobs.stage(lease, CHUNKS)
        jobs.publish(lease, 1)
        return lease.submission


@pytest.fixture
def replacement(authorized):
    admin, tenant, principal, *_ = authorized
    admin.execute("UPDATE app.ingest_jobs SET state='superseded'")
    first = revision(tenant, principal, None, b'%PDF-synthetic-dev90-first')
    assert publish_next() == first
    second = revision(tenant, principal, first.document_id, b'%PDF-synthetic-dev90-second')
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        lease = jobs.claim()
        assert lease.submission == second
        jobs.stage(lease, CHUNKS)
    return admin, tenant, principal, first, lease


def age_retired(admin, version):
    admin.execute("UPDATE app.document_versions SET retired_at=clock_timestamp()-interval '31 days' "
                  "WHERE version_id=%s", (version.version_id,))


def test_retention_clock_starts_after_replacement_and_shared_embedding_survives(replacement):
    admin, tenant, principal, first, lease = replacement
    # A long-lived active upload has no retention deadline until superseded.
    assert admin.execute('SELECT retired_at FROM app.document_versions WHERE version_id=%s',
                         (first.version_id,)).fetchone() == (None,)
    with login('hr_ingest') as connector:
        PostgresJobStore(connector).publish(lease, 1)
    assert admin.execute('SELECT retired_at IS NOT NULL FROM app.document_versions WHERE version_id=%s',
                         (first.version_id,)).fetchone() == (True,)
    assert purge().versions == 0
    age_retired(admin, first)
    admin.execute("UPDATE search.embeddings SET created_at=clock_timestamp()-interval '60 days'")
    shared = admin.execute('SELECT embedding_id FROM search.chunks WHERE version_id=%s',
                           (first.version_id,)).fetchone()[0]
    result = purge()
    assert result.versions == 1 and result.embeddings == 0
    assert admin.execute('SELECT version_id FROM app.document_versions WHERE version_id=%s',
                         (first.version_id,)).fetchall() == []
    assert admin.execute('SELECT job_id FROM app.ingest_jobs WHERE job_id=%s',
                         (first.job_id,)).fetchall() == []
    assert admin.execute('SELECT chunk_id FROM search.chunks WHERE version_id=%s',
                         (first.version_id,)).fetchall() == []
    assert admin.execute('SELECT embedding_id FROM search.embeddings WHERE embedding_id=%s',
                         (shared,)).fetchone() == (shared,)
    with login('hr_retrieval') as connector:
        with connector.transaction(tenant, principal) as conn:
            assert conn.execute('SELECT DISTINCT version_id FROM search.chunks WHERE document_id=%s',
                                (first.document_id,)).fetchall() == [(lease.submission.version_id,)]
    assert purge().versions == 0


def test_deleted_document_retention_removes_bytes_chunks_and_orphans_but_keeps_tombstone(replacement):
    admin, tenant, principal, first, lease = replacement
    with login('hr_app') as connector:
        PostgresDocumentStore(connector).delete(scope_for(tenant, principal), first.document_id,
                                                correlation_id=uuid4())
    assert purge().versions == 0
    with login('hr_ingest') as connector:
        with pytest.raises(LeaseLost):
            PostgresJobStore(connector).publish(lease, 1)
    with login('hr_retrieval') as connector:
        with connector.transaction(tenant, principal) as conn:
            assert conn.execute('SELECT chunk_id FROM search.chunks WHERE document_id=%s',
                                (first.document_id,)).fetchall() == []
    admin.execute("UPDATE app.documents SET deleted_at=clock_timestamp()-interval '31 days' WHERE document_id=%s",
                  (first.document_id,))
    admin.execute("UPDATE search.embeddings SET created_at=clock_timestamp()-interval '60 days'")
    result = purge()
    assert result.versions == 2 and result.embeddings == 1
    assert admin.execute('SELECT version_id FROM app.document_versions WHERE document_id=%s',
                         (first.document_id,)).fetchall() == []
    assert admin.execute('SELECT active_version_id,latest_requested_version_id,deleted_at IS NOT NULL '
                         'FROM app.documents WHERE document_id=%s',
                         (first.document_id,)).fetchone() == (None, None, True)
    assert admin.execute('SELECT count(*) FROM app.audit_events WHERE actor_ref=%s AND action=%s',
                         (SERVICE_ACTOR, 'delete')).fetchone() == (3,)
    assert purge().versions == purge().embeddings == 0


def test_failed_and_incomplete_replacements_preserve_previous_active_version(replacement):
    admin, tenant, principal, first, lease = replacement
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        with pytest.raises(ProviderUnavailable):
            jobs.publish(lease, 2)
        jobs.fail(lease, 'invalid_pdf', retryable=False)
    # Even an artificially old retired timestamp cannot override protected pointers.
    age_retired(admin, first)
    age_retired(admin, lease.submission)
    assert purge().versions == 0
    assert admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                         (first.document_id,)).fetchone() == (first.version_id,)
    with login('hr_retrieval') as connector:
        with connector.transaction(tenant, principal) as conn:
            assert conn.execute('SELECT version_id FROM search.chunks WHERE document_id=%s',
                                (first.document_id,)).fetchall() == [(first.version_id,)]


def test_revoked_references_still_protect_shared_embedding(replacement):
    admin, tenant, principal, first, lease = replacement
    with login('hr_ingest') as connector:
        PostgresJobStore(connector).publish(lease, 1)
    age_retired(admin, first)
    admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s",
                  (first.document_id,))
    admin.execute("UPDATE search.embeddings SET created_at=clock_timestamp()-interval '60 days'")
    assert purge().versions == 1
    assert admin.execute('SELECT count(*) FROM search.chunks WHERE document_id=%s',
                         (first.document_id,)).fetchone() == (1,)
    with login('hr_retrieval') as connector:
        with connector.transaction(tenant, principal) as conn:
            assert conn.execute('SELECT chunk_id FROM search.chunks WHERE document_id=%s',
                                (first.document_id,)).fetchall() == []
    assert purge().embeddings == 0


def test_purge_audit_failure_rolls_back_all_physical_deletions(replacement, caplog):
    admin, _, _, first, lease = replacement
    with login('hr_ingest') as connector:
        PostgresJobStore(connector).publish(lease, 1)
    age_retired(admin, first)
    admin.execute("CREATE FUNCTION app.reject_retention_audit() RETURNS trigger LANGUAGE plpgsql "
                  "AS $$ BEGIN RAISE EXCEPTION 'private synthetic HR text'; END $$")
    admin.execute('CREATE TRIGGER reject_retention_audit BEFORE INSERT ON app.audit_events '
                  'FOR EACH ROW EXECUTE FUNCTION app.reject_retention_audit()')
    with pytest.raises(ProviderUnavailable) as caught:
        purge()
    assert 'private synthetic' not in str(caught.value) + caplog.text
    assert admin.execute('SELECT count(*) FROM app.document_versions WHERE version_id=%s',
                         (first.version_id,)).fetchone() == (1,)
    assert admin.execute('SELECT count(*) FROM search.chunks WHERE version_id=%s',
                         (first.version_id,)).fetchone() == (1,)


@pytest.mark.parametrize('role', ROLES)
def test_cleanup_has_no_runtime_table_grants_or_public_trigger_execution(authorized, role):
    admin, tenant, principal, allowed, _ = authorized
    version = admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                            (allowed,)).fetchone()[0]
    with login(role) as connector:
        for table in ('app.document_versions', 'app.ingest_jobs', 'search.chunks', 'search.embeddings'):
            # The DBA can inspect grants even when the login lacks schema USAGE.
            assert admin.execute('SELECT has_table_privilege(%s,%s,%s)',
                                 (role, table, 'DELETE')).fetchone() == (False,)
        with connector.transaction(tenant, principal) as conn:
            conn.execute("SELECT set_config('app.retention','on',true)")
            if role == 'hr_app':
                assert conn.execute('SELECT app.indexed_chunk_count(%s,%s)',
                                    (allowed, version)).fetchone() == (1,)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute('SELECT app.retire_unreferenced_versions()')
        if role != 'hr_ingest':
            with connector.pool.connection() as conn:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute('SELECT * FROM app.purge_retained(30,10)')
    if role == 'hr_app':
        with login(role) as connector:
            for scoped_tenant, scoped_principal in ((tenant, uuid4()), (uuid4(), principal)):
                with connector.transaction(scoped_tenant, scoped_principal) as conn:
                    conn.execute("SELECT set_config('app.retention','on',true)")
                    assert conn.execute('SELECT app.indexed_chunk_count(%s,%s)',
                                        (allowed, version)).fetchone() == (0,)


@pytest.mark.parametrize('days,batch', [(None, 1), (0, 1), (-1, 1), (36501, 1), (1, 0), (1, 101)])
def test_database_rejects_invalid_policy_without_mutation(authorized, days, batch):
    with login('hr_ingest') as connector:
        with connector.claim_transaction() as conn:
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                conn.execute('SELECT * FROM app.purge_retained(%s,%s)', (days, batch))


def test_bounded_batches_locked_jobs_and_pool_scope_cleanup(replacement):
    admin, _, _, first, lease = replacement
    third = revision(lease.scope.tenant_id, lease.scope.principal_id, first.document_id,
                     b'%PDF-synthetic-dev90-third')
    age_retired(admin, lease.submission)
    # Old staged work is obsolete, but its locked job makes cleanup skip it.
    with admin.transaction():
        admin.execute('SELECT job_id FROM app.ingest_jobs WHERE job_id=%s FOR UPDATE',
                      (lease.submission.job_id,))
        assert purge(RetentionPolicy(days=30, batch_size=1)).versions == 0
    with login('hr_ingest') as connector:
        result = PostgresRetentionStore(connector).purge(RetentionPolicy(days=30, batch_size=1))
        assert result.versions == 1
        with connector.pool.connection() as conn:
            assert conn.execute("SELECT nullif(current_setting('app.tenant_id',true),''), "
                                "nullif(current_setting('app.principal_id',true),''), "
                                "nullif(current_setting('app.retention',true),'')").fetchone() == (None, None, None)
        with pytest.raises(LeaseLost):
            PostgresJobStore(connector).publish(lease, 1)
    assert admin.execute('SELECT active_version_id,latest_requested_version_id FROM app.documents '
                         'WHERE document_id=%s', (first.document_id,)).fetchone() == (first.version_id, third.version_id)


def test_locked_document_is_skipped_and_concurrent_cleaners_remove_version_once(replacement):
    admin, _, _, first, lease = replacement
    with login('hr_ingest') as connector:
        PostgresJobStore(connector).publish(lease, 1)
    age_retired(admin, first)
    with admin.transaction():
        admin.execute('SELECT document_id FROM app.documents WHERE document_id=%s FOR UPDATE',
                      (first.document_id,))
        assert purge().versions == 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: purge(RetentionPolicy(days=30, batch_size=1)), range(2)))
    assert sum(result.versions for result in results) == 1


def test_orphan_age_and_uncommitted_reference_fence_embedding_cleanup(replacement):
    admin, _, _, first, _ = replacement
    embedding = admin.execute('SELECT embedding_id FROM search.chunks WHERE version_id=%s',
                              (first.version_id,)).fetchone()[0]
    # Remove both references as the test DBA; young cache entries still survive.
    admin.execute('DELETE FROM search.chunks WHERE embedding_id=%s', (embedding,))
    assert purge().embeddings == 0
    admin.execute("UPDATE search.embeddings SET created_at=clock_timestamp()-interval '31 days' "
                  'WHERE embedding_id=%s', (embedding,))
    with admin.transaction():
        admin.execute("INSERT INTO search.chunks(tenant_id,document_id,version_id,chunk_id,profile_id,"
                      "page,ordinal,text,embedding_id) SELECT v.tenant_id,v.document_id,v.version_id,%s,"
                      "v.profile_id,1,0,'Synthetic concurrent reference',%s FROM app.document_versions v "
                      "WHERE v.version_id=%s", (uuid4(), embedding, first.version_id))
        # The uncommitted FK reference holds a key lock on the embedding.
        assert purge().embeddings == 0
    assert purge().embeddings == 0
    admin.execute('DELETE FROM search.chunks WHERE embedding_id=%s', (embedding,))
    assert purge().embeddings == 1
    assert purge().embeddings == 0


def test_orphan_audit_failure_is_not_mistaken_for_a_concurrent_reference(replacement):
    admin, _, _, first, _ = replacement
    embedding = admin.execute('SELECT embedding_id FROM search.chunks WHERE version_id=%s',
                              (first.version_id,)).fetchone()[0]
    admin.execute('DELETE FROM search.chunks WHERE embedding_id=%s', (embedding,))
    admin.execute("UPDATE search.embeddings SET created_at=clock_timestamp()-interval '31 days' "
                  'WHERE embedding_id=%s', (embedding,))
    admin.execute("CREATE FUNCTION app.reject_orphan_audit() RETURNS trigger LANGUAGE plpgsql "
                  "AS $$ BEGIN RAISE EXCEPTION USING ERRCODE='23503', MESSAGE='private audit failure'; END $$")
    admin.execute('CREATE TRIGGER reject_orphan_audit BEFORE INSERT ON app.audit_events '
                  'FOR EACH ROW EXECUTE FUNCTION app.reject_orphan_audit()')
    with pytest.raises(ProviderUnavailable):
        purge()
    assert admin.execute('SELECT embedding_id FROM search.embeddings WHERE embedding_id=%s',
                         (embedding,)).fetchone() == (embedding,)


def test_cross_tenant_cleanup_discovers_only_expired_deleted_content(authorized):
    admin, tenant, principal, allowed, _ = authorized
    other = uuid4()
    expired_other = seed(admin, other, principal, deleted=True)
    admin.execute("UPDATE app.documents SET deleted_at=clock_timestamp()-interval '31 days' "
                  'WHERE document_id=%s', (expired_other,))
    # Revoke the uploader too: cleanup is a system capability, not a user read.
    admin.execute('UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s',
                  (expired_other,))
    assert purge().versions == 1
    assert admin.execute('SELECT count(*) FROM app.document_versions WHERE document_id=%s',
                         (expired_other,)).fetchone() == (0,)
    assert admin.execute('SELECT count(*) FROM app.document_versions WHERE document_id=%s',
                         (allowed,)).fetchone() == (1,)
    assert admin.execute('SELECT tenant_id FROM app.audit_events WHERE actor_ref=%s',
                         (SERVICE_ACTOR,)).fetchall() == [(other,)]
    assert admin.execute('SELECT count(*) FROM app.document_versions WHERE tenant_id=%s',
                         (tenant,)).fetchone()[0] > 0


def test_upgrade_gives_existing_obsolete_versions_a_full_retention_interval(database, tmp_path):
    admin, _ = database
    root = Path(__file__).resolve().parents[2]
    for source in sorted((root / 'migrations').glob('*.sql'))[:7]:
        (tmp_path / source.name).write_bytes(source.read_bytes())
    admin.execute('SET ROLE hr_migrator')
    try:
        assert apply_migrations(admin, tmp_path) == tuple(range(1, 8))
    finally:
        admin.execute('RESET ROLE')
    tenant, principal = uuid4(), uuid4()
    active = seed(admin, tenant, principal)
    obsolete = seed(admin, tenant, principal, active=False)
    admin.execute('SET ROLE hr_migrator')
    try:
        assert apply_migrations(admin, root / 'migrations') == (8, 9, 10)
    finally:
        admin.execute('RESET ROLE')
    assert admin.execute('SELECT retired_at FROM app.document_versions WHERE document_id=%s',
                         (active,)).fetchone() == (None,)
    assert admin.execute("SELECT retired_at BETWEEN statement_timestamp()-interval '1 minute' "
                         'AND statement_timestamp() FROM app.document_versions WHERE document_id=%s',
                         (obsolete,)).fetchone() == (True,)


def wait_for_database_lock(admin, pid):
    deadline = monotonic()+3
    while monotonic()<deadline:
        if admin.execute("SELECT wait_event_type='Lock' FROM pg_stat_activity WHERE pid=%s", (pid,)).fetchone() == (True,):
            return
        Event().wait(0.01)
    pytest.fail('Concurrent operation did not reach the expected database lock')


@pytest.mark.parametrize('change', ['delete', 'revision'])
def test_publication_waiting_on_document_rechecks_committed_deletion_or_revision(replacement, change):
    admin, tenant, principal, first, lease = replacement
    started = Event()
    pids = []
    def publish():
        with login('hr_ingest') as connector:
            with connector.pool.connection() as conn:
                pids.append(conn.execute('SELECT pg_backend_pid()').fetchone()[0])
            started.set()
            with pytest.raises(LeaseLost):
                PostgresJobStore(connector).publish(lease, 1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with login('hr_app') as connector:
            with connector.transaction(tenant, principal) as conn:
                if change == 'delete':
                    conn.execute('SELECT app.soft_delete_document(%s)', (first.document_id,))
                else:
                    conn.execute('SELECT * FROM app.submit_pdf(%s,%s,%s,%s,%s)',
                                 (first.document_id, b'%PDF-synthetic-concurrent', 'synthetic', 3, 'v1'))
                future = pool.submit(publish)
                assert started.wait(3)
                wait_for_database_lock(admin, pids[0])
            future.result(timeout=5)
    assert admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                         (first.document_id,)).fetchone() == (first.version_id,)
