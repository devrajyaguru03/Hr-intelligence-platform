"""Exact, profile-compatible passage retrieval through the restricted read login."""

from collections.abc import Callable
from math import hypot, isfinite
from time import monotonic
from uuid import uuid4

from pgvector import Vector
import psycopg
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from .postgres import DatabaseRole, PostgresConnector
from ..application.ports import AuditWriter, QueryEmbedder
from ..domain.audit import AuditEvent
from ..domain.errors import (
    InaccessibleObject, IncompatibleEmbedding, InvalidRetrieval,
    PermissionDenied, ProviderUnavailable,
)
from ..domain.evidence import DocumentEvidence, PageRef
from ..domain.identity import TrustedScope
from ..domain.indexing import IndexingProfile

MAX_PASSAGES = 8
MAX_QUERY_BYTES = 2048

# Materialization separates scope/profile filtering from distance evaluation.
# Ranking this intermediate relation cannot use an approximate vector index.
_SEARCH = """WITH candidates AS MATERIALIZED (
    SELECT c.document_id,c.version_id,c.page,c.chunk_id,c.text,e.embedding
    FROM search.chunks c
    JOIN search.embeddings e USING (tenant_id,profile_id,embedding_id)
    JOIN app.indexing_profiles p USING (tenant_id,profile_id)
    JOIN app.documents d ON d.tenant_id=c.tenant_id AND d.document_id=c.document_id
    WHERE c.tenant_id=%s AND d.deleted_at IS NULL AND d.active_version_id=c.version_id
      AND p.model=%s AND p.dimensions=%s AND p.chunker_version=%s
      AND e.dimensions=p.dimensions AND public.vector_norm(e.embedding)>0
)
SELECT document_id,version_id,page,chunk_id,text FROM candidates
ORDER BY embedding OPERATOR(public.<=>) %s::public.vector,document_id,version_id,page,chunk_id
LIMIT %s
"""

_PAGE = """SELECT c.document_id,c.version_id,c.page,c.chunk_id,c.text
FROM search.chunks c
JOIN app.documents d ON d.tenant_id=c.tenant_id AND d.document_id=c.document_id
WHERE c.tenant_id=%s AND c.document_id=%s AND c.version_id=%s AND c.page=%s
  AND d.deleted_at IS NULL AND d.active_version_id=c.version_id
ORDER BY c.ordinal,c.chunk_id LIMIT %s
"""


def _evidence(rows: list[tuple]) -> tuple[DocumentEvidence, ...]:
    return tuple(DocumentEvidence(document_id=row[0], document_version_id=row[1],
                                  page=row[2], chunk_id=row[3], excerpt=row[4]) for row in rows)


def _query(query: str, k: int) -> None:
    if type(k) is not int or not 1 <= k <= MAX_PASSAGES:
        raise InvalidRetrieval("Result limit must be between 1 and 8")
    try:
        valid = (isinstance(query, str) and bool(query.strip()) and "\x00" not in query
                 and len(query.encode("utf-8")) <= MAX_QUERY_BYTES)
    except UnicodeError:
        valid = False
    if not valid:
        raise InvalidRetrieval("Query must be nonblank UTF-8 text within 2048 bytes")


def _vector(values: tuple[float, ...], dimensions: int) -> Vector:
    try:
        valid = (isinstance(values, tuple) and len(values) == dimensions
                 and all(type(v) in (float, int) and isfinite(v) for v in values))
    except OverflowError:
        valid = False
    if not valid:
        raise IncompatibleEmbedding("Query embedding is incompatible")
    norm = hypot(*values)
    if not isfinite(norm) or norm == 0:
        raise IncompatibleEmbedding("Query embedding is incompatible")
    # Normalize before float32 adaptation to avoid overflow and underflow.
    return Vector([v / norm for v in values])


class PostgresPassageReader:
    """Implement PassageReader with per-read RLS and mandatory content-free audit.

    Inject the configured current profile, query embedder and application-role
    audit writer at the process boundary. No database transaction spans a model
    call. An audit failure prevents evidence from being returned.
    """

    def __init__(self, connector: PostgresConnector, embedder: QueryEmbedder,
                 profile: IndexingProfile, audit: AuditWriter) -> None:
        """Require a retrieval connector and a supported profile or raise ValueError."""
        if connector.role != DatabaseRole.RETRIEVAL:
            raise ValueError("Passage reads require the retrieval database role")
        if not 1 <= profile.dimensions <= 16000:
            raise ValueError("Unsupported retrieval dimensions")
        self._connector = connector
        self._embedder = embedder
        self._profile = profile
        self._audit = audit

    def _read(self, scope: TrustedScope,
              operation: Callable[[], tuple[DocumentEvidence, ...]]) -> tuple[DocumentEvidence, ...]:
        started = monotonic()
        result: tuple[DocumentEvidence, ...] = ()
        outcome = "failed"
        try:
            if "documents:read" not in scope.capabilities:
                raise PermissionDenied()
            result = operation()
            outcome = "allowed"
            return result
        except (PermissionDenied, InaccessibleObject):
            outcome = "denied"
            raise
        except (psycopg.Error, PoolTimeout, ValidationError, IndexError, TypeError):
            raise ProviderUnavailable("Passage storage unavailable") from None
        finally:
            self._audit.append(scope, AuditEvent(
                correlation_id=uuid4(), action="denied_access" if outcome == "denied" else "access",
                outcome=outcome, latency_ms=min(2_147_483_647, int((monotonic() - started) * 1000)),
                evidence_ids=tuple(item.chunk_id for item in result),
            ))

    def search(self, scope: TrustedScope, query: str, k: int) -> tuple[DocumentEvidence, ...]:
        """Return 0–k authorized current-profile excerpts; raise port-defined failures."""
        def operation() -> tuple[DocumentEvidence, ...]:
            _query(query, k)
            vector = _vector(self._embedder.embed_query(self._profile, query), self._profile.dimensions)
            with self._connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                rows = conn.execute(_SEARCH, (
                    scope.tenant_id, self._profile.model, self._profile.dimensions,
                    self._profile.chunker_version, vector, k,
                )).fetchall()
                if len(rows) > k:
                    raise ProviderUnavailable("Invalid passage result")
                return _evidence(rows)
        return self._read(scope, operation)

    def page(self, scope: TrustedScope, ref: PageRef) -> tuple[DocumentEvidence, ...]:
        """Reauthorize an active page; return its first eight indexed excerpts in order."""
        def operation() -> tuple[DocumentEvidence, ...]:
            checked = PageRef.model_validate(ref)
            with self._connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                rows = conn.execute(_PAGE, (scope.tenant_id, checked.document_id,
                                           checked.document_version_id, checked.page, MAX_PASSAGES)).fetchall()
                if not rows:
                    raise InaccessibleObject()
                if len(rows) > MAX_PASSAGES:
                    raise ProviderUnavailable("Invalid passage result")
                return _evidence(rows)
        return self._read(scope, operation)
