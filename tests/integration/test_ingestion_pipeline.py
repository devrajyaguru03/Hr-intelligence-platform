"""DEV-89 durable recovery and authorization through real least-privilege logins."""

from pathlib import Path
from threading import Event
import os
import sys
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest

from test_authorization import authorized, login, ROLES
from test_documents import scope_for, submit
from test_jobs import make_due, expire
from hr_intelligence_platform.backend.adapters.documents import PostgresDocumentStore
from hr_intelligence_platform.backend.adapters.jobs import PostgresJobStore
from hr_intelligence_platform.backend.adapters.pdf_extraction import BoundedPdfExtractor
from hr_intelligence_platform.backend.adapters.tokenization import GoogleTokenizer
from hr_intelligence_platform.backend.application.chunking import CHUNKER_VERSION, PageChunker
from hr_intelligence_platform.backend.application.pdf_ingestion import text_key
from hr_intelligence_platform.backend.domain.errors import LeaseLost, ProviderUnavailable
from hr_intelligence_platform.backend.domain.extraction import ExtractedPage, ExtractionResult
from hr_intelligence_platform.backend.domain.indexing import IndexedChunk, IndexingProfile
from hr_intelligence_platform.backend.worker import WorkerDependencies, process_next

pytestmark = pytest.mark.integration
PROFILE = IndexingProfile(model='synthetic-dev89', dimensions=3, chunker_version=CHUNKER_VERSION)
RESULT = ExtractionResult(status='partial', total_pages=4, pages=(
    ExtractedPage(page=1, text=' Synthetic first '), ExtractedPage(page=3, text='Synthetic second'),
    ExtractedPage(page=4, text='Synthetic third'),
))


class CharacterTokenizer:
    def ends(self, text):
        return tuple(range(1, len(text) + 1))


@pytest.fixture
def pipeline(authorized):
    admin, tenant, principal, *_ = authorized
    admin.execute("UPDATE app.ingest_jobs SET state='superseded'")
    with login('hr_app') as app:
        submission = submit(PostgresDocumentStore(app), scope_for(tenant, principal), profile=PROFILE)
    return admin, tenant, principal, submission


def test_partial_provider_failure_reuses_durable_cache_without_open_transaction(pipeline):
    admin, tenant, principal, submission = pipeline
    parser = Mock()
    parser.extract.return_value = RESULT
    seen = []
    fail_second = True
    with login('hr_ingest') as connector:
        store = PostgresJobStore(connector)
        def embed(profile, texts):
            nonlocal fail_second
            assert profile == PROFILE
            # Inspect the server, not just a fake's transaction flag. Even a
            # one-connection pool must be available while a provider executes.
            assert admin.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                                 "AND usename='hr_ingest' AND xact_start IS NOT NULL").fetchone() == (0,)
            seen.extend(texts)
            if fail_second and texts == ('Synthetic second',):
                fail_second = False
                raise ProviderUnavailable('private synthetic provider details')
            return tuple((1., 2., 3.) for _ in texts)
        embedder = Mock(embed=Mock(side_effect=embed))
        deps = WorkerDependencies(store, embedder)
        chunker = PageChunker(CharacterTokenizer())
        assert process_next(deps, store, parser, chunker, batch_size=1) == 'retry'
        assert admin.execute('SELECT count(*) FROM search.chunks WHERE version_id=%s',
                             (submission.version_id,)).fetchone() == (1,)
        chunk_id = admin.execute('SELECT chunk_id FROM search.chunks WHERE version_id=%s',
                                 (submission.version_id,)).fetchone()[0]
        make_due(admin, submission)
        assert process_next(deps, store, parser, chunker, batch_size=1) == 'complete'
        assert seen == [' Synthetic first ', 'Synthetic second', 'Synthetic second', 'Synthetic third']
        assert admin.execute('SELECT chunk_id,text FROM search.chunks WHERE version_id=%s AND page=1',
                             (submission.version_id,)).fetchone() == (chunk_id, ' Synthetic first ')
    with login('hr_app') as app:
        status = PostgresDocumentStore(app).status(scope_for(tenant, principal), submission.job_id,
                                                 correlation_id=uuid4())
    assert status.state == 'complete' and status.indexed_chunks == 3
    assert status.total_pages == 4 and status.extracted_pages == (1, 3, 4)


@pytest.mark.parametrize('change', ['wrong_tenant', 'wrong_principal', 'wrong_job', 'wrong_token',
                                    'expired', 'revoked', 'deleted', 'replaced'])
def test_source_cache_and_progress_reject_invalid_authority(pipeline, change, caplog):
    admin, tenant, principal, submission = pipeline
    with login('hr_ingest') as connector:
        store = PostgresJobStore(connector)
        lease = store.claim()
        if change == 'wrong_tenant':
            lease = lease.model_copy(update={'scope': scope_for(uuid4(), principal)})
        elif change == 'wrong_principal':
            lease = lease.model_copy(update={'scope': scope_for(tenant, uuid4())})
        elif change == 'wrong_job':
            lease = lease.model_copy(update={'submission': submission.model_copy(update={'job_id': uuid4()})})
        elif change == 'wrong_token':
            lease = lease.model_copy(update={'token': uuid4()})
        elif change == 'expired':
            expire(admin, lease)
        elif change == 'revoked':
            admin.execute('UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s',
                          (submission.document_id,))
        elif change == 'deleted':
            admin.execute('UPDATE app.documents SET deleted_at=clock_timestamp() WHERE document_id=%s',
                          (submission.document_id,))
        else:
            with login('hr_app') as app:
                submit(PostgresDocumentStore(app), scope_for(tenant, principal), submission.document_id,
                       pdf=b'%PDF-synthetic-replacement', profile=PROFILE)
        for operation in (lambda: store.source(lease), lambda: store.cached(lease, (text_key('synthetic'),)),
                          lambda: store.coverage(lease, RESULT)):
            with pytest.raises(LeaseLost) as error:
                operation()
            assert str(lease.token) not in str(error.value) + caplog.text
    assert admin.execute('SELECT page_count FROM app.document_versions WHERE version_id=%s',
                         (submission.version_id,)).fetchone() == (None,)
    assert admin.execute("SELECT count(*) FROM app.audit_events WHERE run_id=%s AND outcome='denied'",
                         (lease.submission.job_id,)).fetchone()[0] >= 3


@pytest.mark.parametrize('change', ['model', 'dimensions', 'chunker_version', 'tenant'])
def test_cache_cannot_cross_profile_or_tenant_and_profile_change_creates_new_version(pipeline, change):
    admin, tenant, principal, first = pipeline
    with login('hr_ingest') as conn:
        store = PostgresJobStore(conn)
        lease = store.claim()
        store.stage(lease, (IndexedChunk(page=1, ordinal=0, text='synthetic cache', embedding=(1., 2., 3.)),))
        assert store.cached(lease, (text_key('synthetic cache'),))
        store.publish(lease, 1)
    profile = PROFILE
    document_id = first.document_id
    if change == 'tenant':
        tenant, document_id = uuid4(), None
    else:
        value = {'model': 'new-model', 'dimensions': 2, 'chunker_version': 'new-chunker'}[change]
        profile = PROFILE.model_copy(update={change: value})
    with login('hr_app') as conn:
        second = submit(PostgresDocumentStore(conn), scope_for(tenant, principal), document_id, profile=profile)
    assert second.version_id != first.version_id
    with login('hr_ingest') as conn:
        store = PostgresJobStore(conn)
        lease = store.claim()
        assert lease.submission == second
        assert store.source(lease).profile == profile
        assert store.cached(lease, (text_key('synthetic cache'),)) == {}


def test_cache_reused_across_authorized_documents_in_same_tenant(pipeline):
    _, tenant, principal, _ = pipeline
    with login('hr_ingest') as conn:
        store = PostgresJobStore(conn)
        lease = store.claim()
        store.stage(lease, (IndexedChunk(page=1, ordinal=0, text='same text', embedding=(1., 2., 3.)),))
        store.publish(lease, 1)
    with login('hr_app') as conn:
        submit(PostgresDocumentStore(conn), scope_for(tenant, principal), profile=PROFILE)
    with login('hr_ingest') as conn:
        store = PostgresJobStore(conn)
        lease = store.claim()
        assert store.cached(lease, (text_key('same text'),)) == {text_key('same text'): (1., 2., 3.)}


def test_crashed_worker_cache_survives_reclaim_and_stale_token_is_denied(pipeline):
    admin, _, _, submission = pipeline
    with login('hr_ingest') as connector:
        store = PostgresJobStore(connector)
        first = store.claim()
        store.stage(first, (IndexedChunk(page=1, ordinal=0, text=' Synthetic first ', embedding=(1., 2., 3.)),))
        expire(admin, first)
        assert store.claim() is None
        make_due(admin, submission)
        parser, embedder = Mock(), Mock()
        parser.extract.return_value = RESULT
        embedder.embed.side_effect = lambda p, ts: tuple((1., 2., 3.) for _ in ts)
        assert process_next(WorkerDependencies(store, embedder), store, parser,
                            PageChunker(CharacterTokenizer()), batch_size=1) == 'complete'
        assert [call.args[1] for call in embedder.embed.call_args_list] == [
            ('Synthetic second',), ('Synthetic third',)]
        with pytest.raises(LeaseLost):
            store.source(first)


def test_independent_heartbeat_renews_during_model_call(pipeline):
    _, _, _, _ = pipeline
    with login('hr_ingest') as connector:
        store = PostgresJobStore(connector)
        renew = store.renew
        renewed = Event()
        calls = []
        def record(lease):
            result = renew(lease)
            calls.append(result.expires_at)
            if len(calls) >= 2:
                renewed.set()
            return result
        store.renew = record
        parser, embedder = Mock(), Mock()
        parser.extract.return_value = RESULT
        def embed(profile, texts):
            assert renewed.wait(3), 'Lease renewal must run while the provider is blocked'
            return tuple((1., 2., 3.) for _ in texts)
        embedder.embed.side_effect = embed
        assert process_next(WorkerDependencies(store, embedder), store, parser,
                            PageChunker(CharacterTokenizer()), heartbeat_seconds=0.01) == 'complete'
        assert calls[1] > calls[0]


def test_revocation_during_embedding_prevents_staging_and_publication(pipeline):
    admin, _, _, submission = pipeline
    parser, embedder = Mock(), Mock()
    parser.extract.return_value = RESULT
    def embed(profile, texts):
        admin.execute('UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s',
                      (submission.document_id,))
        return tuple((1., 2., 3.) for _ in texts)
    embedder.embed.side_effect = embed
    with login('hr_ingest') as connector:
        store = PostgresJobStore(connector)
        assert process_next(WorkerDependencies(store, embedder), store, parser,
                            PageChunker(CharacterTokenizer())) == 'lease_lost'
    assert admin.execute('SELECT count(*) FROM search.chunks WHERE version_id=%s',
                         (submission.version_id,)).fetchone() == (0,)
    assert admin.execute('SELECT active_version_id FROM app.documents WHERE document_id=%s',
                         (submission.document_id,)).fetchone() == (None,)


@pytest.mark.parametrize('role', ROLES)
def test_new_routines_have_no_public_or_unrelated_role_access(pipeline, role):
    _, tenant, principal, submission = pipeline
    if role == 'hr_ingest':
        return  # This role's authorized and denied calls are covered above.
    with login(role) as connector:
        for sql, params in (
            ('SELECT * FROM app.ingestion_source(%s,%s)', (submission.job_id, uuid4())),
            ('SELECT * FROM app.ingestion_cache(%s,%s,%s)', (submission.job_id, uuid4(), '[]')),
            ('SELECT app.ingestion_coverage(%s,%s,%s,%s)', (submission.job_id, uuid4(), 1, [1])),
        ):
            with connector.transaction(tenant, principal) as conn:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql, params)


def test_database_rejects_malicious_cache_keys_and_invalid_coverage(pipeline):
    _, tenant, principal, _ = pipeline
    with login('hr_ingest') as connector:
        store = PostgresJobStore(connector)
        lease = store.claim()
        for keys in ('["\'; DROP SCHEMA app; --"]', '[null]', '[]', '{}'):
            with connector.transaction(tenant, principal) as conn:
                with pytest.raises(psycopg.errors.InvalidParameterValue):
                    conn.execute('SELECT * FROM app.ingestion_cache(%s,%s,%s)',
                                 (lease.submission.job_id, lease.token, keys))
        for total, pages in ((0, []), (1, [2]), (2, [1, 1]), (2, [2, 1]), (None, [1]), (2, [None])):
            with connector.transaction(tenant, principal) as conn:
                with pytest.raises(psycopg.errors.InvalidParameterValue):
                    conn.execute('SELECT app.ingestion_coverage(%s,%s,%s,%s)',
                                 (lease.submission.job_id, lease.token, total, pages))
        store.coverage(lease, RESULT)


@pytest.mark.skipif(sys.platform != 'linux', reason='Requires approved Linux parser isolation')
def test_real_pdf_parser_tokenizer_graph_and_database(authorized):
    from evals.fixtures import ROOT
    admin, tenant, principal, *_ = authorized
    admin.execute("UPDATE app.ingest_jobs SET state='superseded'")
    tokenizer_path = os.getenv('HR_TEST_TOKENIZER_PATH')
    if not tokenizer_path:
        pytest.fail('Provision HR_TEST_TOKENIZER_PATH for full pipeline verification')
    with login('hr_app') as app:
        submission = submit(PostgresDocumentStore(app), scope_for(tenant, principal),
                            pdf=(ROOT / 'pdfs/partial_scan.pdf').read_bytes(), profile=PROFILE)
    with login('hr_ingest') as conn:
        store = PostgresJobStore(conn)
        embedder = Mock()
        embedder.embed.side_effect = lambda p, ts: tuple((1., 2., 3.) for _ in ts)
        assert process_next(WorkerDependencies(store, embedder), store, BoundedPdfExtractor(),
                            PageChunker(GoogleTokenizer(Path(tokenizer_path)))) == 'complete'
    with login('hr_app') as app:
        status = PostgresDocumentStore(app).status(scope_for(tenant, principal), submission.job_id,
                                                 correlation_id=uuid4())
    assert status.state == 'complete' and status.total_pages > len(status.extracted_pages) > 0
    assert status.indexed_chunks > 0
