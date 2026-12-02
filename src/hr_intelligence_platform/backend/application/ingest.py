"""Document use cases over small storage ports; no HTTP or database dependencies."""

from typing import Literal
from uuid import UUID

from .ports import AuditWriter, DocumentDeleter, DocumentStatusReader, DocumentWriter
from ..domain.audit import AuditEvent
from ..domain.errors import (
    ApplicationError, InaccessibleObject, PermissionDenied, UnsupportedUpload, UploadTooLarge,
)
from ..domain.identity import TrustedScope
from ..domain.indexing import IndexingProfile, JobStatus, Submission

MAX_PDF_BYTES = 10 * 1024 * 1024


class DocumentService:
    """Validate uploads and coordinate audited, authorized storage operations."""

    def __init__(self, writer: DocumentWriter, reader: DocumentStatusReader,
                 deleter: DocumentDeleter, audit: AuditWriter, profile: IndexingProfile,
                 *, max_bytes: int = MAX_PDF_BYTES) -> None:
        """Inject ports/profile; raise ValueError for limits outside database bounds."""
        if type(max_bytes) is not int or not 5 <= max_bytes <= MAX_PDF_BYTES:
            raise ValueError("PDF limit must be between 5 and 10485760 bytes")
        self._writer, self._reader, self._deleter = writer, reader, deleter
        self._audit, self._profile = audit, profile
        self.max_bytes = max_bytes

    def reject(self, scope: TrustedScope, action: Literal["upload", "access", "delete"],
               error: ApplicationError, correlation_id: UUID) -> None:
        """Persist content-free failure metadata; propagate audit unavailability."""
        denied = isinstance(error, (InaccessibleObject, PermissionDenied))
        self._audit.append(scope, AuditEvent(
            correlation_id=correlation_id, action="denied_access" if denied else action,
            outcome="denied" if denied else "failed", latency_ms=0,
        ))

    def submit(self, scope: TrustedScope, document_id: UUID | None,
               pdf: bytes, correlation_id: UUID) -> Submission:
        """Validate and atomically submit; raise typed validation/access/provider failures."""
        try:
            if "documents:write" not in scope.capabilities:
                raise InaccessibleObject()
            if len(pdf) > self.max_bytes:
                raise UploadTooLarge()
            if not pdf.startswith(b"%PDF-"):
                raise UnsupportedUpload()
            return self._writer.submit(scope, document_id, pdf, self._profile,
                                       correlation_id=correlation_id)
        except ApplicationError as error:
            self.reject(scope, "upload", error, correlation_id)
            raise

    def status(self, scope: TrustedScope, job_id: UUID, correlation_id: UUID) -> JobStatus:
        """Return current authorized progress or raise a typed access/provider failure."""
        try:
            if "documents:read" not in scope.capabilities:
                raise InaccessibleObject()
            return self._reader.status(scope, job_id, correlation_id=correlation_id)
        except ApplicationError as error:
            self.reject(scope, "access", error, correlation_id)
            raise

    def delete(self, scope: TrustedScope, document_id: UUID, correlation_id: UUID) -> None:
        """Remove visibility with a transactional audit, or raise a typed failure."""
        try:
            if "documents:write" not in scope.capabilities:
                raise InaccessibleObject()
            self._deleter.delete(scope, document_id, correlation_id=correlation_id)
        except ApplicationError as error:
            self.reject(scope, "delete", error, correlation_id)
            raise
