"""Lease-fenced PostgreSQL implementation of the ingestion job port."""

from collections.abc import Iterator
from contextlib import contextmanager
from math import isfinite
import re
from typing import get_args
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from .postgres import DatabaseRole, PostgresConnector
from ..domain.errors import LeaseLost, ProviderUnavailable
from ..domain.identity import TrustedScope
from ..domain.indexing import FailureReason, IndexedChunk, IndexingProfile, Lease, Submission
from ..domain.ingestion import IngestionSource
from ..domain.extraction import ExtractionResult

MAX_STAGE_CHUNKS = 128


class PostgresJobStore:
    """Use only reviewed routines; runtime code never receives table-write grants."""

    def __init__(self, connector: PostgresConnector) -> None:
        """Accept an ingestion connector; raise ValueError for any other role."""
        if connector.role != DatabaseRole.INGESTION:
            raise ValueError('Job operations require the ingestion database role')
        self._connector = connector

    def claim(self) -> Lease | None:
        """Claim one eligible job or return None; raise safe ProviderUnavailable."""
        try:
            with self._connector.claim_transaction() as conn:
                row = conn.execute('SELECT * FROM app.claim_job()').fetchone()
                if row is None:
                    return None
                return Lease(
                    scope=TrustedScope(tenant_id=row[0], principal_id=row[1],
                                       capabilities=frozenset({'documents:write'})),
                    submission=Submission(document_id=row[2], version_id=row[3], job_id=row[4]),
                    token=row[5], expires_at=row[6],
                )
        except (psycopg.Error, ValidationError):
            raise ProviderUnavailable() from None

    def _audit(self, conn: psycopg.Connection, lease: Lease, *, denied: bool = False) -> None:
        conn.execute(
            "INSERT INTO app.audit_events "
            "(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms,evidence_ids) "
            "VALUES (%s,%s,%s,%s,%s,%s,0,%s)",
            (lease.scope.tenant_id, uuid4(), lease.submission.job_id, lease.scope.principal_id,
             'denied_access' if denied else 'access', 'denied' if denied else 'allowed',
             [lease.submission.version_id]),
        )

    @contextmanager
    def _operation(self, lease: Lease) -> Iterator[psycopg.Connection]:
        try:
            with self._connector.transaction(lease.scope.tenant_id, lease.scope.principal_id) as conn:
                yield conn
                self._audit(conn, lease)
        except psycopg.errors.NoDataFound:
            # The failed mutation has rolled back. Audit separately, without
            # retaining the token or a database diagnostic in the public error.
            try:
                with self._connector.transaction(lease.scope.tenant_id, lease.scope.principal_id) as conn:
                    self._audit(conn, lease, denied=True)
            except psycopg.Error:
                raise ProviderUnavailable() from None
            raise LeaseLost() from None
        except (psycopg.Error, ValidationError):
            raise ProviderUnavailable() from None

    def renew(self, lease: Lease) -> Lease:
        """Extend a live lease; raise LeaseLost or ProviderUnavailable on failure."""
        with self._operation(lease) as conn:
            row = conn.execute('SELECT app.renew_job(%s,%s)',
                               (lease.submission.job_id, lease.token)).fetchone()
            if row is None:
                raise ProviderUnavailable()
            return Lease(submission=lease.submission, scope=lease.scope, token=lease.token,
                         expires_at=row[0])

    def source(self, lease: Lease) -> IngestionSource:
        """Return a lease-authorized PDF/profile, or safe LeaseLost/ProviderUnavailable."""
        with self._operation(lease) as conn:
            row = conn.execute('SELECT * FROM app.ingestion_source(%s,%s)',
                               (lease.submission.job_id, lease.token)).fetchone()
            if row is None:
                raise ProviderUnavailable()
            return IngestionSource(pdf=row[0], profile=IndexingProfile(
                model=row[1], dimensions=row[2], chunker_version=row[3]))

    def cached(self, lease: Lease, hashes: tuple[str, ...]) -> dict[str, tuple[float, ...]]:
        """Read bounded tenant/profile cache entries; reject malformed keys before I/O."""
        if (not isinstance(hashes, tuple) or not 1 <= len(hashes) <= 128
                or any(not isinstance(key, str) or not re.fullmatch('[0-9a-f]{64}', key) for key in hashes)):
            raise ValueError('Invalid cache keys')
        with self._operation(lease) as conn:
            rows = conn.execute('SELECT * FROM app.ingestion_cache(%s,%s,%s)',
                                (lease.submission.job_id, lease.token, Jsonb(hashes))).fetchall()
            result = {}
            for key, vector in rows:
                if (key not in hashes or not isinstance(vector, list) or not vector
                        or any(type(v) not in (int, float) or not isfinite(v) for v in vector)):
                    raise ProviderUnavailable()
                result[key] = tuple(vector)
            return result

    def coverage(self, lease: Lease, result: ExtractionResult) -> None:
        """Persist validated extraction coverage, or raise LeaseLost/ProviderUnavailable."""
        if not isinstance(result, ExtractionResult):
            raise ValueError('Validated extraction required')
        with self._operation(lease) as conn:
            conn.execute('SELECT app.ingestion_coverage(%s,%s,%s,%s)',
                         (lease.submission.job_id, lease.token, result.total_pages,
                          list(result.extracted_pages)))

    def stage(self, lease: Lease, chunks: tuple[IndexedChunk, ...]) -> None:
        """Stage 1–128 validated chunks; raise ValueError, LeaseLost or ProviderUnavailable."""
        if not isinstance(chunks, tuple) or not 1 <= len(chunks) <= MAX_STAGE_CHUNKS:
            raise ValueError('Chunk batches must contain between 1 and 128 chunks')
        if not all(isinstance(chunk, IndexedChunk) for chunk in chunks):
            raise ValueError('Chunk batches require validated chunks')
        with self._operation(lease) as conn:
            conn.execute('SELECT app.stage_job(%s,%s,%s)',
                         (lease.submission.job_id, lease.token,
                          Jsonb([chunk.model_dump(mode='json') for chunk in chunks])))

    def publish(self, lease: Lease, expected_chunks: int) -> None:
        """Publish a complete index; raise ValueError, LeaseLost or ProviderUnavailable."""
        if type(expected_chunks) is not int or not 1 <= expected_chunks <= 2147483647:
            raise ValueError('Expected chunk count must be a positive PostgreSQL integer')
        with self._operation(lease) as conn:
            conn.execute('SELECT app.publish_job(%s,%s,%s)',
                         (lease.submission.job_id, lease.token, expected_chunks))

    def fail(self, lease: Lease, reason: FailureReason, *, retryable: bool) -> None:
        """Record an allowlisted failure; raise ValueError, LeaseLost or ProviderUnavailable."""
        if reason not in get_args(FailureReason) or type(retryable) is not bool:
            raise ValueError('Failure reason and retry flag must be allowlisted values')
        with self._operation(lease) as conn:
            conn.execute('SELECT app.fail_job(%s,%s,%s,%s)',
                         (lease.submission.job_id, lease.token, reason, retryable))
