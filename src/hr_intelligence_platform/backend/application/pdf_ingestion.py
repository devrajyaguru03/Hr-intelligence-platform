"""One leased ingestion attempt, independent of graph and database libraries."""

from collections.abc import Callable
from hashlib import sha256
from math import isfinite

from .chunking import CHUNKER_VERSION, PageChunker
from .ports import Embedder, IngestionStore, JobStore, PdfExtractor
from ..domain.errors import ProviderUnavailable
from ..domain.extraction import ExtractionResult, TextChunk
from ..domain.indexing import IndexedChunk, IndexingProfile, Lease

MAX_BATCH_BYTES = 8192
MAX_BATCH_TEXTS = 16


def text_key(text: str) -> str:
    """Hash exact UTF-8 provider input; preserve case, whitespace and Unicode."""
    return sha256(text.encode('utf-8')).hexdigest()


class IngestionAttempt:
    """Coordinate small, independently committed operations for one live lease."""

    def __init__(self, jobs: JobStore, storage: IngestionStore, extractor: PdfExtractor,
                 chunker: PageChunker, embedder: Embedder, lease: Lease,
                 check_lease: Callable[[], None], *, batch_size: int = 4) -> None:
        """Inject capabilities; raise ValueError for batches outside provider bounds."""
        if type(batch_size) is not int or not 1 <= batch_size <= MAX_BATCH_TEXTS:
            raise ValueError('Batch size must be between 1 and 16')
        self._jobs, self._storage, self._extractor = jobs, storage, extractor
        self._chunker, self._embedder, self._lease = chunker, embedder, lease
        self._check, self._batch_size = check_lease, batch_size

    def extract(self) -> tuple[IndexingProfile, ExtractionResult]:
        """Read authorized source and record real coverage outside parser execution."""
        self._check()
        source = self._storage.source(self._lease)
        if source.profile.chunker_version != CHUNKER_VERSION:
            raise ProviderUnavailable()
        result = self._extractor.extract(source.pdf)
        self._check()
        self._storage.coverage(self._lease, result)
        return source.profile, result

    def chunk(self, result: ExtractionResult) -> tuple[TextChunk, ...]:
        """Return deterministic page-local chunks; raise ValueError for invalid extraction."""
        self._check()
        return self._chunker.chunks(result)

    def batch(self, chunks: tuple[TextChunk, ...], offset: int) -> tuple[TextChunk, ...]:
        """Select a bounded batch, keeping provider input within 8 KiB and 16 texts."""
        selected: list[TextChunk] = []
        size = 0
        for chunk in chunks[offset:offset + self._batch_size]:
            length = len(chunk.text.encode('utf-8'))
            if size + length > MAX_BATCH_BYTES:
                break
            selected.append(chunk)
            size += length
        return tuple(selected)

    def embed(self, profile: IndexingProfile,
              batch: tuple[TextChunk, ...]) -> tuple[IndexedChunk, ...]:
        """Reuse cache, embed only unique misses, validate every vector before staging.

        Cache reads return before the provider is called. Successful preceding
        batches remain durable even if this batch raises ProviderUnavailable.
        """
        self._check()
        by_key = {text_key(chunk.text): chunk.text for chunk in batch}
        vectors = self._storage.cached(self._lease, tuple(by_key))
        if not set(vectors).issubset(by_key):
            raise ProviderUnavailable()
        missing = tuple(key for key in by_key if key not in vectors)
        if missing:
            self._check()
            generated = self._embedder.embed(profile, tuple(by_key[key] for key in missing))
            if not isinstance(generated, tuple) or len(generated) != len(missing):
                raise ProviderUnavailable()
            vectors.update(zip(missing, generated))
        for vector in vectors.values():
            if (not isinstance(vector, tuple) or len(vector) != profile.dimensions
                    or any(type(v) not in (float, int) or not isfinite(v) for v in vector)
                    or not any(vector)):
                raise ProviderUnavailable()
        self._check()
        return tuple(IndexedChunk(page=c.page, ordinal=c.ordinal, text=c.text,
                                  embedding=vectors[text_key(c.text)]) for c in batch)

    def stage(self, chunks: tuple[IndexedChunk, ...]) -> None:
        """Commit one complete batch under the current lease, retaining stable chunk IDs."""
        self._check()
        self._jobs.stage(self._lease, chunks)

    def finish(self, count: int) -> None:
        """Publish only after all deterministic chunks have been staged."""
        self._check()
        self._jobs.publish(self._lease, count)

    def fail(self, result: ExtractionResult) -> None:
        """Record a parser's allowlisted failure, retrying only unavailable isolation."""
        self._check()
        if result.reason is None:
            raise ValueError('Failed extraction required')
        self._jobs.fail(self._lease, result.reason, retryable=result.reason == 'unavailable')
