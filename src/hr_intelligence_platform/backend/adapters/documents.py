"""PostgreSQL document operations, each committed together with its audit event."""

from uuid import UUID, uuid4

import psycopg
from pydantic import ValidationError

from .postgres import DatabaseRole, PostgresConnector
from ..domain.errors import InaccessibleObject, ProviderUnavailable
from ..domain.identity import TrustedScope
from ..domain.indexing import IndexingProfile, JobStatus, Submission


def _audit(conn: psycopg.Connection, scope: TrustedScope, correlation_id: UUID,
           action: str, evidence: tuple[UUID, ...]) -> None:
    conn.execute(
        "INSERT INTO app.audit_events "
        "(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms,evidence_ids) "
        "VALUES (%s,%s,%s,%s,%s,'allowed',0,%s)",
        (scope.tenant_id, uuid4(), correlation_id, scope.principal_id, action, list(evidence)),
    )


class PostgresDocumentStore:
    """Implement submission, status and deletion through the application login only."""

    def __init__(self, connector: PostgresConnector) -> None:
        """Require the application role; raise ValueError for any other connector."""
        if connector.role != DatabaseRole.APPLICATION:
            raise ValueError("Document operations require the application database role")
        self._connector = connector

    def submit(self, scope: TrustedScope, document_id: UUID | None, pdf: bytes,
               profile: IndexingProfile, *, correlation_id: UUID) -> Submission:
        """Atomically save/deduplicate bytes/version/job/audit, or raise a safe failure."""
        if "documents:write" not in scope.capabilities:
            raise InaccessibleObject()
        try:
            with self._connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                row = conn.execute("SELECT document_id,version_id,job_id FROM "
                                   "app.submit_pdf(%s,%s,%s,%s,%s)",
                                   (document_id, pdf, profile.model, profile.dimensions,
                                    profile.chunker_version)).fetchone()
                if row is None:
                    raise ProviderUnavailable()
                result = Submission(document_id=row[0], version_id=row[1], job_id=row[2])
                _audit(conn, scope, correlation_id, "upload", (result.version_id,))
            return result
        except psycopg.errors.InsufficientPrivilege:
            raise InaccessibleObject() from None
        except (psycopg.Error, ValidationError):
            raise ProviderUnavailable() from None

    def status(self, scope: TrustedScope, job_id: UUID, *, correlation_id: UUID) -> JobStatus:
        """Read authorized progress and audit; conceal missing/deleted/revoked jobs."""
        if "documents:read" not in scope.capabilities:
            raise InaccessibleObject()
        try:
            with self._connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                row = conn.execute(
                    "SELECT j.document_id,j.version_id,j.job_id,j.state,v.page_count,"
                    "v.extracted_pages,j.failure_code,app.indexed_chunk_count(j.document_id,j.version_id) "
                    "FROM app.ingest_jobs j "
                    "JOIN app.document_versions v USING(tenant_id,document_id,version_id) "
                    "WHERE j.tenant_id=%s AND j.job_id=%s", (scope.tenant_id, job_id),
                ).fetchone()
                if row is None:
                    raise InaccessibleObject()
                # Retry remains queued to clients; its internal transient error is
                # not a terminal failure. Staged chunks are not readable by hr_app.
                result = JobStatus(document_id=row[0], version_id=row[1], job_id=row[2],
                                   state="queued" if row[3] == "retry" else row[3],
                                   total_pages=row[4], extracted_pages=tuple(row[5]),
                                   reason=row[6] if row[3] == "failed" else None, indexed_chunks=row[7])
                _audit(conn, scope, correlation_id, "access", (job_id,))
            return result
        except (psycopg.Error, ValidationError):
            raise ProviderUnavailable() from None

    def delete(self, scope: TrustedScope, document_id: UUID, *, correlation_id: UUID) -> None:
        """Soft-delete with an atomic audit; raise InaccessibleObject/ProviderUnavailable."""
        if "documents:write" not in scope.capabilities:
            raise InaccessibleObject()
        try:
            with self._connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                conn.execute("SELECT app.soft_delete_document(%s)", (document_id,))
                _audit(conn, scope, correlation_id, "delete", (document_id,))
        except psycopg.errors.InsufficientPrivilege:
            raise InaccessibleObject() from None
        except psycopg.Error:
            raise ProviderUnavailable() from None
