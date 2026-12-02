"""Offline job adapter validation and safe failure contracts."""

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest

from hr_intelligence_platform.backend.adapters.jobs import PostgresJobStore
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole, PostgresConnector
from hr_intelligence_platform.backend.domain.errors import LeaseLost, ProviderUnavailable
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.indexing import IndexedChunk, Lease, Submission
from hr_intelligence_platform.backend.domain.extraction import ExtractionResult
from hr_intelligence_platform.backend.worker import postgres_worker_dependencies


@pytest.fixture
def lease():
    return Lease(submission=Submission(document_id=uuid4(), version_id=uuid4(), job_id=uuid4()),
                 scope=TrustedScope(tenant_id=uuid4(), principal_id=uuid4()), token=uuid4(),
                 expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc))


@pytest.fixture
def store():
    connector = Mock(role=DatabaseRole.INGESTION)
    conn = Mock()
    @contextmanager
    def transaction(*args):
        yield conn
    connector.transaction = Mock(side_effect=transaction)
    connector.claim_transaction = Mock(side_effect=transaction)
    return PostgresJobStore(connector), conn, connector


def test_claim_idle_and_typed_result(store, lease):
    jobs, conn, connector = store
    conn.execute.return_value.fetchone.return_value = None
    assert jobs.claim() is None
    conn.execute.return_value.fetchone.return_value = (
        lease.scope.tenant_id, lease.scope.principal_id, lease.submission.document_id,
        lease.submission.version_id, lease.submission.job_id, lease.token, lease.expires_at,
    )
    assert jobs.claim().token == lease.token
    connector.transaction.assert_not_called()


@pytest.mark.parametrize('method', ['claim', 'renew', 'stage', 'publish', 'fail', 'source', 'cached', 'coverage'])
def test_provider_diagnostics_are_hidden(store, lease, method, caplog):
    jobs, conn, _ = store
    conn.execute.side_effect = psycopg.OperationalError('private synthetic credential')
    args = {'claim': (), 'renew': (lease,), 'stage': (lease, (IndexedChunk(page=1, ordinal=0,
            text='synthetic', embedding=(1, 2, 3)),)), 'publish': (lease, 1), 'fail': (lease, 'unavailable'),
            'source': (lease,), 'cached': (lease, ('0' * 64,)),
            'coverage': (lease, ExtractionResult(status='failed', reason='invalid_pdf'))}
    with pytest.raises(ProviderUnavailable) as error:
        getattr(jobs, method)(*args[method], **({'retryable': True} if method == 'fail' else {}))
    assert 'private' not in str(error.value) + caplog.text


def test_stale_lease_is_audited_without_token(store, lease):
    jobs, conn, connector = store
    conn.execute.side_effect = [psycopg.errors.NoDataFound('private'), Mock()]
    with pytest.raises(LeaseLost):
        jobs.renew(lease)
    assert connector.transaction.call_count == 2
    audit_values = conn.execute.call_args.args[1]
    assert 'denied_access' in audit_values
    assert lease.token not in audit_values
    assert str(lease.token) not in repr(lease)


@pytest.mark.parametrize('count', [0, -1, True, 1.5, 2147483648])
def test_invalid_publication_count_never_reaches_database(store, lease, count):
    jobs, conn, _ = store
    with pytest.raises(ValueError):
        jobs.publish(lease, count)
    conn.execute.assert_not_called()


def test_invalid_batches_and_failure_codes_fail_before_io(store, lease):
    jobs, conn, _ = store
    for batch in ((), ('not a chunk',), tuple(range(129))):
        with pytest.raises(ValueError):
            jobs.stage(lease, batch)
    with pytest.raises(ValueError):
        jobs.fail(lease, "'; DROP SCHEMA app; --", retryable=True)
    with pytest.raises(ValueError):
        jobs.fail(lease, 'unavailable', retryable=1)
    conn.execute.assert_not_called()


@pytest.mark.parametrize('role', [DatabaseRole.APPLICATION, DatabaseRole.RETRIEVAL, DatabaseRole.REPORTING])
def test_wrong_role_cannot_build_jobs_or_claim(role):
    connector = Mock(role=role)
    with pytest.raises(ValueError):
        PostgresJobStore(connector)
    # Exercise the guard without constructing a real pool or reading a DSN.
    with pytest.raises(ValueError):
        with PostgresConnector.claim_transaction(connector):
            pytest.fail('wrong role must be rejected')
    connector.pool.connection.assert_not_called()


def test_entry_point_composes_job_store(store):
    _, _, connector = store
    embedder = Mock()
    dependencies = postgres_worker_dependencies(connector, embedder)
    assert isinstance(dependencies.jobs, PostgresJobStore)
    assert dependencies.embedder is embedder


@pytest.mark.parametrize('keys', [(), ('x',), ("'; DROP SCHEMA app; --",), (None,), ['0' * 64],
                                ('0' * 64,) * 129])
def test_cache_keys_are_validated_before_database_access(store, lease, keys):
    jobs, conn, _ = store
    with pytest.raises(ValueError):
        jobs.cached(lease, keys)
    conn.execute.assert_not_called()


def test_new_reads_validate_database_outputs_without_exposing_source(store, lease):
    jobs, conn, _ = store
    conn.execute.return_value.fetchone.return_value = (b'%PDF-synthetic-private', 'synthetic', 3, 'v1')
    source = jobs.source(lease)
    assert source.profile.dimensions == 3
    assert 'private' not in repr(source)
    conn.execute.return_value.fetchone.return_value = (b'invalid-private', 'synthetic', 3, 'v1')
    with pytest.raises(ProviderUnavailable) as error:
        jobs.source(lease)
    assert 'private' not in str(error.value)


@pytest.mark.parametrize('rows', [[('unexpected', [1, 2, 3])], [('0' * 64, None)],
                                [('0' * 64, [float('inf')])], [('0' * 64, [True])]])
def test_cache_invalid_database_output_is_safe(store, lease, rows):
    jobs, conn, _ = store
    conn.execute.return_value.fetchall.return_value = rows
    with pytest.raises(ProviderUnavailable):
        jobs.cached(lease, ('0' * 64,))
