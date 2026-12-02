"""Deterministic workflow recovery, bounds and failure contracts; no paid calls."""

from datetime import datetime, timezone
from contextlib import contextmanager
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest

from hr_intelligence_platform.backend.application.chunking import CHUNKER_VERSION, PageChunker
from hr_intelligence_platform.backend.application.lease_heartbeat import LeaseHeartbeat
from hr_intelligence_platform.backend.application.pdf_ingestion import IngestionAttempt, text_key
from hr_intelligence_platform.backend.domain.errors import LeaseLost, ProviderUnavailable
from hr_intelligence_platform.backend.domain.extraction import ExtractedPage, ExtractionResult, TextChunk
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.indexing import IndexedChunk, IndexingProfile, Lease, Submission
from hr_intelligence_platform.backend.domain.ingestion import IngestionSource
from hr_intelligence_platform.backend.worker import WorkerDependencies, process_next

PROFILE = IndexingProfile(model='synthetic', dimensions=3, chunker_version=CHUNKER_VERSION)


class MemoryStore:
    """Durable fake with tenant/profile-scoped cache and stable chunk upserts."""

    def __init__(self):
        self.lease = Lease(submission=Submission(document_id=uuid4(), version_id=uuid4(), job_id=uuid4()),
                           scope=TrustedScope(tenant_id=uuid4(), principal_id=uuid4()), token=uuid4(),
                           expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc))
        self.profile = PROFILE
        self.cache = {}
        self.chunks = {}
        self.progress = None
        self.failures = []
        self.published = None
        self.lost = False
        self.idle = False

    def claim(self):
        return None if self.idle else self.lease

    def renew(self, lease):
        self.check(lease)
        return lease

    def check(self, lease):
        if self.lost or lease.token != self.lease.token or lease.scope != self.lease.scope:
            raise LeaseLost()

    def source(self, lease):
        self.check(lease)
        return IngestionSource(pdf=b'%PDF-synthetic', profile=self.profile)

    def cached(self, lease, hashes):
        self.check(lease)
        return {h: self.cache[(lease.scope.tenant_id, self.profile, h)] for h in hashes
                if (lease.scope.tenant_id, self.profile, h) in self.cache}

    def coverage(self, lease, result):
        self.check(lease)
        self.progress = result

    def stage(self, lease, chunks):
        self.check(lease)
        for c in chunks:
            self.cache[(lease.scope.tenant_id, self.profile, text_key(c.text))] = c.embedding
            self.chunks[(c.page, c.ordinal)] = c

    def publish(self, lease, expected_chunks):
        self.check(lease)
        assert len(self.chunks) == expected_chunks
        self.published = expected_chunks

    def fail(self, lease, reason, *, retryable):
        self.check(lease)
        self.failures.append((reason, retryable))


class CharacterTokenizer:
    def ends(self, text):
        return tuple(range(1, len(text) + 1))


def extraction(*texts):
    return ExtractionResult(status='complete', total_pages=len(texts),
                            pages=tuple(ExtractedPage(page=i, text=t) for i, t in enumerate(texts, 1)))


def setup(result=None):
    store = MemoryStore()
    extractor = Mock()
    extractor.extract.return_value = result or extraction(' Synthetic first ', 'Second', 'Third')
    embedder = Mock()
    embedder.embed.side_effect = lambda profile, texts: tuple((1., 2., 3.) for _ in texts)
    return store, extractor, embedder, PageChunker(CharacterTokenizer())


def process(store, extractor, embedder, chunker, **kwargs):
    return process_next(WorkerDependencies(store, embedder), store, extractor, chunker, **kwargs)


def test_partial_embedding_failure_reuses_prior_batches_and_preserves_source():
    store, parser, embedder, chunker = setup()
    embedder.embed.side_effect = [( (1., 2., 3.), ), ProviderUnavailable('synthetic private error')]
    assert process(store, parser, embedder, chunker, batch_size=1) == 'retry'
    assert store.published is None and len(store.chunks) == 1
    assert store.failures == [('unavailable', True)]
    assert store.chunks[(1, 0)].text == ' Synthetic first '
    embedder.embed.reset_mock(side_effect=True)
    embedder.embed.side_effect = lambda profile, texts: tuple((1., 2., 3.) for _ in texts)
    assert process(store, parser, embedder, chunker, batch_size=1) == 'complete'
    assert [call.args[1] for call in embedder.embed.call_args_list] == [('Second',), ('Third',)]
    assert store.published == 3
    assert store.progress.extracted_pages == (1, 2, 3)


def test_duplicate_text_embeds_once_and_retry_upserts_same_positions():
    store, parser, embedder, chunker = setup(extraction('same', 'same', 'same'))
    assert process(store, parser, embedder, chunker) == 'complete'
    embedder.embed.assert_called_once_with(PROFILE, ('same',))
    assert len(store.chunks) == 3 and len(store.cache) == 1
    assert process(store, parser, embedder, chunker) == 'complete'
    assert embedder.embed.call_count == 1 and len(store.chunks) == 3


def test_cache_isolation_for_model_dimension_and_tenant():
    store, parser, embedder, chunker = setup(extraction('same'))
    assert process(store, parser, embedder, chunker) == 'complete'
    for profile in (PROFILE.model_copy(update={'model': 'other'}),
                    PROFILE.model_copy(update={'dimensions': 2})):
        store.profile = profile
        embedder.embed.side_effect = lambda p, t: tuple(tuple(1. for _ in range(p.dimensions)) for _ in t)
        assert process(store, parser, embedder, chunker) == 'complete'
    store.lease = store.lease.model_copy(update={'scope': TrustedScope(tenant_id=uuid4(), principal_id=uuid4())})
    assert process(store, parser, embedder, chunker) == 'complete'
    assert embedder.embed.call_count == 4


def test_unknown_chunker_profile_is_never_silently_reinterpreted():
    store, parser, embedder, chunker = setup()
    store.profile = PROFILE.model_copy(update={'chunker_version': 'old'})
    assert process(store, parser, embedder, chunker) == 'retry'
    parser.extract.assert_not_called()
    embedder.embed.assert_not_called()
    assert not store.chunks


@pytest.mark.parametrize('reason', ['encrypted', 'invalid_pdf', 'image_only', 'limit_exceeded', 'unavailable'])
def test_extraction_failure_records_coverage_and_allowlisted_reason(reason):
    result = ExtractionResult(status='failed', reason=reason, total_pages=3,
                              pages=(ExtractedPage(page=1, text='synthetic'),))
    store, parser, embedder, chunker = setup(result)
    assert process(store, parser, embedder, chunker) == ('retry' if reason == 'unavailable' else 'failed')
    assert store.progress == result
    assert store.failures == [(reason, reason == 'unavailable')]
    embedder.embed.assert_not_called()


def test_partial_extraction_publishes_real_coverage_only():
    result = ExtractionResult(status='partial', total_pages=3,
                              pages=(ExtractedPage(page=2, text='synthetic'),))
    store, parser, embedder, chunker = setup(result)
    assert process(store, parser, embedder, chunker) == 'complete'
    assert store.progress.extracted_pages == (2,) and store.published == 1


@pytest.mark.parametrize('vectors', [(), ((1., 2.),), ((float('nan'), 1., 2.),),
                                    ((0., 0., 0.),), ((True, 2., 3.),), ((1., 2., 3.),) * 2])
def test_malformed_provider_result_is_not_staged(vectors):
    store, parser, embedder, chunker = setup(extraction('synthetic'))
    embedder.embed.side_effect = None
    embedder.embed.return_value = vectors
    assert process(store, parser, embedder, chunker) == 'retry'
    assert not store.chunks and store.published is None


def test_lease_lost_during_model_call_stops_stage_publish_and_failure_write():
    store, parser, embedder, chunker = setup()
    def revoke(profile, texts):
        store.lost = True
        return tuple((1., 2., 3.) for _ in texts)
    embedder.embed.side_effect = revoke
    assert process(store, parser, embedder, chunker) == 'lease_lost'
    assert not store.chunks and not store.failures and store.published is None


def test_idle_does_not_extract_or_embed():
    store, parser, embedder, chunker = setup()
    store.idle = True
    assert process(store, parser, embedder, chunker) == 'idle'
    parser.extract.assert_not_called()
    embedder.embed.assert_not_called()


def test_batch_count_and_byte_bounds():
    store, parser, embedder, chunker = setup(extraction(*('a' * 2048 for _ in range(20))))
    assert process(store, parser, embedder, chunker, batch_size=16) == 'complete'
    for call in embedder.embed.call_args_list:
        assert len(call.args[1]) <= 16
        assert sum(len(t.encode('utf-8')) for t in call.args[1]) <= 8192
    assert store.published > 25  # Exercise more graph steps than its default recursion limit.


def test_batch_selector_limits_unique_multibyte_text_before_provider_io():
    store, parser, embedder, chunker = setup()
    attempt = IngestionAttempt(store, store, parser, chunker, embedder, store.lease, lambda: None,
                               batch_size=16)
    chunks = tuple(TextChunk(page=1, ordinal=i, text='界' * 599 + str(i), token_count=600)
                   for i in range(10))
    assert len(attempt.batch(chunks, 0)) == 4
    assert len(attempt.batch(chunks, 8)) == 2
    small = tuple(TextChunk(page=1, ordinal=i, text=str(i), token_count=1) for i in range(20))
    assert len(attempt.batch(small, 0)) == 16


@pytest.mark.parametrize('kwargs', [{'batch_size': 0}, {'batch_size': True}, {'batch_size': 17},
                                  {'heartbeat_seconds': 21}, {'heartbeat_seconds': float('nan')}])
def test_bad_worker_configuration_does_not_claim(kwargs):
    store, parser, embedder, chunker = setup()
    store.claim = Mock()
    with pytest.raises(ValueError):
        process(store, parser, embedder, chunker, **kwargs)
    store.claim.assert_not_called()


def test_background_renewal_failure_is_observed_and_thread_stops():
    jobs = Mock()
    lease = MemoryStore().lease
    called = Event()
    def renew(value):
        if jobs.renew.call_count > 1:
            called.set()
            raise LeaseLost('private diagnostic')
        return value
    jobs.renew.side_effect = renew
    with LeaseHeartbeat(jobs, lease, interval=0.001) as heartbeat:
        assert called.wait(2)
        assert heartbeat._failed.wait(2)
        with pytest.raises(LeaseLost) as error:
            heartbeat.check()
        assert 'private' not in str(error.value)
    assert not heartbeat._thread.is_alive()


def test_graph_disables_content_tracing_even_when_environment_enabled(monkeypatch, caplog):
    from langsmith import get_tracing_context
    store, parser, embedder, chunker = setup(extraction('private synthetic HR content'))
    monkeypatch.setenv('LANGSMITH_TRACING', 'true')
    def embed(profile, texts):
        assert get_tracing_context()['enabled'] is False
        return ((1., 2., 3.),)
    embedder.embed.side_effect = embed
    assert process(store, parser, embedder, chunker) == 'complete'
    assert 'private synthetic HR content' not in caplog.text
    assert str(store.lease.token) not in caplog.text


def test_source_and_chunk_reprs_do_not_expose_contents():
    source = IngestionSource(pdf=b'%PDF-private', profile=PROFILE)
    chunk = IndexedChunk(page=1, ordinal=0, text=' private synthetic ', embedding=(1., 2., 3.))
    assert 'private' not in repr(source) + repr(chunk)
    assert chunk.text == ' private synthetic '
    assert text_key('x ') != text_key('x')


def test_chunk_failure_is_terminal_and_heartbeat_is_cleaned_up():
    store, parser, embedder, chunker = setup()
    chunker.chunks = Mock(side_effect=ValueError('private bad tokenizer'))
    assert process(store, parser, embedder, chunker) == 'failed'
    assert store.failures == [('limit_exceeded', False)]
    embedder.embed.assert_not_called()


@pytest.mark.parametrize('failure', [ProviderUnavailable, RuntimeError])
def test_background_unavailability_never_prints_private_diagnostics(failure, caplog):
    jobs = Mock()
    lease = MemoryStore().lease
    jobs.renew.side_effect = [lease, failure('private synthetic diagnostic')]
    with LeaseHeartbeat(jobs, lease, interval=0.001) as heartbeat:
        assert heartbeat._failed.wait(2)
        with pytest.raises(ProviderUnavailable) as error:
            heartbeat.check()
    assert 'private' not in str(error.value) + caplog.text
    assert not heartbeat._thread.is_alive()


def test_cli_without_enabled_models_fails_without_reading_tokenizer_or_database(monkeypatch, capsys):
    from hr_intelligence_platform.backend import worker
    monkeypatch.setenv('HR_MODELS_ENABLED', '0')
    monkeypatch.setenv('HR_TOKENIZER_PATH', '/private-synthetic-path')
    tokenizer, connector = Mock(), Mock()
    monkeypatch.setattr(worker, 'GoogleTokenizer', tokenizer)
    monkeypatch.setattr(worker, 'open_connector', connector)
    assert worker.main() == 1
    tokenizer.assert_not_called()
    connector.assert_not_called()
    assert 'private-synthetic-path' not in capsys.readouterr().err


def test_cli_composes_real_workflow_capabilities_and_closes_resources(monkeypatch, capsys):
    from hr_intelligence_platform.backend import worker
    from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
    monkeypatch.setenv('HR_TOKENIZER_PATH', '/operator-provisioned/tokenizer')
    monkeypatch.setattr(worker, 'model_config_from_environment', Mock(return_value=ModelConfig()))
    monkeypatch.setattr(worker, 'GoogleTokenizer', Mock(return_value=CharacterTokenizer()))
    connector = Mock()
    jobs = Mock()
    jobs.claim.return_value = None
    closed = []
    @contextmanager
    def database(role):
        try:
            yield connector
        finally:
            closed.append('database')
    @contextmanager
    def models(*args, **kwargs):
        try:
            yield Mock(embedder=Mock())
        finally:
            closed.append('models')
    monkeypatch.setattr(worker, 'open_connector', database)
    monkeypatch.setattr(worker, 'open_model_resources', models)
    readiness = Mock()
    monkeypatch.setattr(worker, 'PostgresReadiness', readiness)
    monkeypatch.setattr(worker, 'PostgresJobStore', Mock(return_value=jobs))
    assert worker.main() == 0
    assert capsys.readouterr().out == 'Ingestion outcome: idle\n'
    readiness.return_value.check.assert_called_once_with()
    assert closed == ['database', 'models']
