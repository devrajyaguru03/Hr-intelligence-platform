"""Actual-login leasing, concurrency, fencing and recovery with synthetic data."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from test_authorization import authorized, login, ROLES
from test_documents import scope_for, submit
from hr_intelligence_platform.backend.adapters.documents import PostgresDocumentStore
from hr_intelligence_platform.backend.adapters.jobs import PostgresJobStore
from hr_intelligence_platform.backend.domain.errors import LeaseLost, ProviderUnavailable
from hr_intelligence_platform.backend.domain.indexing import IndexedChunk

pytestmark = pytest.mark.integration
CHUNKS = (IndexedChunk(page=1, ordinal=0, text='Synthetic DEV-87 passage', embedding=(1, 2, 3)),)


@pytest.fixture
def queued(authorized):
    admin, tenant, principal, *_ = authorized
    # Old authorization fixtures are not queued ingestion candidates.
    admin.execute("UPDATE app.ingest_jobs SET state='superseded'")
    with login('hr_app') as connector:
        submission = submit(PostgresDocumentStore(connector), scope_for(tenant, principal))
    return admin, tenant, principal, submission


def expire(admin, lease):
    admin.execute("UPDATE app.ingest_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' "
                  "WHERE job_id=%s", (lease.submission.job_id,))


def make_due(admin, submission):
    admin.execute("UPDATE app.ingest_jobs SET next_attempt_at=clock_timestamp()-interval '1 second' "
                  "WHERE job_id=%s", (submission.job_id,))


def test_two_workers_only_one_claim_and_one_publication(queued):
    admin, _, _, submission = queued
    def claim(_):
        with login('hr_ingest') as connector:
            return PostgresJobStore(connector).claim()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, range(2)))
    assert sum(result is not None for result in results) == 1
    lease = next(result for result in results if result is not None)
    assert lease.submission == submission
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        renewed = jobs.renew(lease)
        assert renewed.expires_at > lease.expires_at and renewed.token == lease.token
        jobs.stage(renewed, CHUNKS)
        jobs.stage(renewed, CHUNKS)  # Idempotent staging.
        with pytest.raises(ProviderUnavailable):
            jobs.publish(renewed, 2)
        assert admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                             (submission.document_id,)).fetchone() == (None,)
        jobs.publish(renewed, 1)
        with pytest.raises(LeaseLost):
            jobs.publish(renewed, 1)
    assert admin.execute('SELECT state,lease_token FROM app.ingest_jobs WHERE job_id=%s',
                         (submission.job_id,)).fetchone() == ('complete', None)
    assert admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                         (submission.document_id,)).fetchone() == (submission.version_id,)


def test_killed_worker_reclaimed_after_backoff_and_old_token_fenced(queued):
    admin, _, _, submission = queued
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        first = jobs.claim()
        expire(admin, first)
        for operation in (lambda: jobs.renew(first), lambda: jobs.stage(first, CHUNKS),
                          lambda: jobs.publish(first, 1),
                          lambda: jobs.fail(first, 'unavailable', retryable=True)):
            with pytest.raises(LeaseLost):
                operation()
        assert jobs.claim() is None  # Reclaim schedules a bounded retry.
        assert admin.execute('SELECT state,attempt,next_attempt_at>clock_timestamp() '
                             'FROM app.ingest_jobs WHERE job_id=%s', (submission.job_id,)).fetchone() == ('retry', 1, True)
        make_due(admin, submission)
        second = jobs.claim()
        assert second.token != first.token
        with pytest.raises(LeaseLost):
            jobs.stage(first, CHUNKS)
        jobs.stage(second, CHUNKS)
        jobs.publish(second, 1)


def test_retries_stop_at_five_and_public_failure_is_safe(queued):
    admin, tenant, principal, submission = queued
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        for attempt in range(1, 6):
            lease = jobs.claim()
            assert lease is not None
            jobs.fail(lease, 'unavailable', retryable=True)
            row = admin.execute("SELECT state,attempt,extract(epoch FROM next_attempt_at-clock_timestamp()) "
                                "FROM app.ingest_jobs WHERE job_id=%s", (submission.job_id,)).fetchone()
            assert row[:2] == ('failed' if attempt == 5 else 'retry', attempt)
            assert 0 < row[2] <= 300
            make_due(admin, submission)
        assert jobs.claim() is None
    with login('hr_app') as connector:
        status = PostgresDocumentStore(connector).status(scope_for(tenant, principal), submission.job_id,
                                                        correlation_id=uuid4())
        assert status.state == 'failed' and status.reason == 'unavailable'


@pytest.mark.parametrize('change', ['wrong_tenant', 'wrong_principal', 'wrong_token', 'wrong_job',
                                    'revoked', 'deleted', 'replaced'])
def test_every_mutation_rejects_wrong_or_revoked_authority(queued, change):
    admin, tenant, principal, submission = queued
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        lease = jobs.claim()
        if change == 'wrong_tenant':
            lease = lease.model_copy(update={'scope': scope_for(uuid4(), principal)})
        elif change == 'wrong_principal':
            lease = lease.model_copy(update={'scope': scope_for(tenant, uuid4())})
        elif change == 'wrong_token':
            lease = lease.model_copy(update={'token': uuid4()})
        elif change == 'wrong_job':
            lease = lease.model_copy(update={'submission': submission.model_copy(update={'job_id': uuid4()})})
        elif change == 'revoked':
            admin.execute('UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s',
                          (submission.document_id,))
        elif change == 'deleted':
            admin.execute('UPDATE app.documents SET deleted_at=clock_timestamp() WHERE document_id=%s',
                          (submission.document_id,))
        else:
            with login('hr_app') as app:
                submit(PostgresDocumentStore(app), scope_for(tenant, principal), submission.document_id,
                       pdf=b'%PDF-synthetic-new-version')
        for operation in (lambda: jobs.renew(lease), lambda: jobs.stage(lease, CHUNKS),
                          lambda: jobs.publish(lease, 1),
                          lambda: jobs.fail(lease, 'invalid_pdf', retryable=False)):
            with pytest.raises(LeaseLost):
                operation()
    assert admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                         (submission.document_id,)).fetchone() == (None,)


def test_source_reads_require_exact_live_lease_and_reset_on_pool_reuse(queued):
    admin, tenant, principal, submission = queued
    with login('hr_ingest') as connector:
        lease = PostgresJobStore(connector).claim()
        with connector.transaction(tenant, principal) as conn:
            assert conn.execute('SELECT pdf_bytes FROM app.document_versions').fetchall() == []
            conn.execute("SELECT set_config('app.lease_token',%s,true)", (str(lease.token),))
            assert len(conn.execute('SELECT pdf_bytes FROM app.document_versions').fetchall()) == 1
            expire(admin, lease)
            assert conn.execute('SELECT pdf_bytes FROM app.document_versions').fetchall() == []
        with connector.pool.connection() as conn:
            assert not conn.execute("SELECT current_setting('app.lease_token',true)").fetchone()[0]
        with connector.transaction(tenant, principal) as conn:
            conn.execute("SELECT set_config('app.lease_token',%s,true)", ("'; DROP SCHEMA app; --",))
            assert conn.execute('SELECT pdf_bytes FROM app.document_versions').fetchall() == []


@pytest.mark.parametrize('role', ROLES)
def test_claim_and_mutation_privileges_are_narrow(queued, role):
    _, tenant, principal, submission = queued
    with login(role) as connector:
        with connector.transaction(tenant, principal) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute('SELECT lease_token FROM app.ingest_jobs')
        if role != 'hr_ingest':
            for query, parameters in [('SELECT * FROM app.claim_job()', ()),
                                      ('SELECT app.renew_job(%s,%s)', (submission.job_id, uuid4())),
                                      ('SELECT app.lock_lease(%s,%s)', (submission.job_id, uuid4()))]:
                with connector.pool.connection() as conn:
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        conn.execute(query, parameters)


def test_invalid_dimensions_roll_back_entire_batch_and_preserve_old_active_version(queued):
    admin, tenant, principal, submission = queued
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        lease = jobs.claim()
        invalid = IndexedChunk(page=2, ordinal=0, text='synthetic-invalid', embedding=(1,))
        with pytest.raises(ProviderUnavailable):
            jobs.stage(lease, CHUNKS + (invalid,))
        assert admin.execute('SELECT count(*) FROM search.chunks WHERE version_id=%s',
                             (submission.version_id,)).fetchone() == (0,)
        jobs.stage(lease, CHUNKS)
        jobs.publish(lease, 1)
    with login('hr_app') as connector:
        revised = submit(PostgresDocumentStore(connector), scope_for(tenant, principal),
                         submission.document_id, pdf=b'%PDF-synthetic-revision')
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        lease = jobs.claim()
        assert lease.submission == revised
        jobs.fail(lease, 'invalid_pdf', retryable=False)
    assert admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                         (submission.document_id,)).fetchone() == (submission.version_id,)


def test_concurrent_publication_with_same_token_only_one_commits(queued):
    _, _, _, _ = queued
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        lease = jobs.claim()
        jobs.stage(lease, CHUNKS)
    def publish(_):
        with login('hr_ingest') as connector:
            try:
                PostgresJobStore(connector).publish(lease, 1)
                return 'complete'
            except LeaseLost:
                return 'lost'
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(publish, range(2))) == ['complete', 'lost']


def test_claim_skips_locked_candidate_and_expired_final_attempt_is_terminal(queued):
    admin, tenant, principal, first = queued
    with login('hr_app') as connector:
        second = submit(PostgresDocumentStore(connector), scope_for(tenant, principal))
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        with admin.transaction():
            admin.execute('SELECT job_id FROM app.ingest_jobs WHERE job_id=%s FOR UPDATE', (first.job_id,))
            lease = jobs.claim()
            assert lease.submission == second
        admin.execute('UPDATE app.ingest_jobs SET attempt=5 WHERE job_id=%s', (second.job_id,))
        expire(admin, lease)
        # First queued job still claims normally; cleanup is bounded on later polls.
        first_lease = jobs.claim()
        assert first_lease.submission == first
        assert jobs.claim() is None
        assert admin.execute('SELECT state,failure_code FROM app.ingest_jobs WHERE job_id=%s',
                             (second.job_id,)).fetchone() == ('failed', 'unavailable')


def test_publication_audit_failure_rolls_back_visibility_and_completion(queued):
    admin, _, _, submission = queued
    with login('hr_ingest') as connector:
        jobs = PostgresJobStore(connector)
        lease = jobs.claim()
        jobs.stage(lease, CHUNKS)
        admin.execute("CREATE FUNCTION app.synthetic_reject_job_audit() RETURNS trigger LANGUAGE plpgsql "
                      "AS $$ BEGIN RAISE EXCEPTION 'synthetic private audit failure'; END $$")
        admin.execute('CREATE TRIGGER synthetic_reject_job_audit BEFORE INSERT ON app.audit_events '
                      'FOR EACH ROW EXECUTE FUNCTION app.synthetic_reject_job_audit()')
        with pytest.raises(ProviderUnavailable):
            jobs.publish(lease, 1)
    assert admin.execute('SELECT state FROM app.ingest_jobs WHERE job_id=%s',
                         (submission.job_id,)).fetchone() == ('running',)
    assert admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                         (submission.document_id,)).fetchone() == (None,)
