"""HTTP endpoints and payloads for bounded PDF submission and progress."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from starlette.concurrency import run_in_threadpool

from .auth import require_capability
from .uploads import read_upload
from ..application.ingest import DocumentService
from ..domain.errors import ApplicationError, ProviderUnavailable
from ..domain.identity import TrustedScope
from ..domain.indexing import JobStatus, Submission
from ..domain.evidence import PageRef
from ..domain import Text

UploadAccepted = Submission
router = APIRouter()


class PageExcerpt(PageRef):
    """Authorized excerpt returned when a caller opens a citation."""

    excerpt: Text


def document_service(request: Request) -> DocumentService:
    """Return configured document operations or fail closed with 503."""
    service = getattr(request.app.state, "documents", None)
    if service is None:
        raise ProviderUnavailable()
    return service


@router.post("/v1/documents", status_code=202, response_model=Submission, tags=["documents"],
             openapi_extra={"requestBody": {"required": True, "content": {
                 "multipart/form-data": {"schema": {
                     "type": "object", "required": ["file"], "additionalProperties": False,
                     "properties": {"file": {"type": "string", "format": "binary"},
                                    "document_id": {"type": "string", "format": "uuid"}},
                 }},
             }}})
async def upload_document(
    request: Request,
    scope: Annotated[TrustedScope, Depends(require_capability("documents:write", object_access=True))],
    service: Annotated[DocumentService, Depends(document_service)],
) -> Submission:
    """Stream one bounded multipart PDF; return atomic version/job IDs or safe errors."""
    try:
        pdf, document_id = await read_upload(request, service.max_bytes)
    except ApplicationError as error:
        await run_in_threadpool(service.reject, scope, "upload", error, request.state.correlation_id)
        raise
    return await run_in_threadpool(service.submit, scope, document_id, pdf, request.state.correlation_id)


@router.get("/v1/jobs/{job_id}", response_model=JobStatus, tags=["documents"])
def job_status(
    job_id: UUID, request: Request,
    scope: Annotated[TrustedScope, Depends(require_capability("documents:read", object_access=True))],
    service: Annotated[DocumentService, Depends(document_service)],
) -> JobStatus:
    """Return authorized job coverage and public progress, concealing inaccessible IDs."""
    return service.status(scope, job_id, request.state.correlation_id)


@router.delete("/v1/documents/{document_id}", status_code=204, tags=["documents"])
def delete_document(
    document_id: UUID, request: Request,
    scope: Annotated[TrustedScope, Depends(require_capability("documents:write", object_access=True))],
    service: Annotated[DocumentService, Depends(document_service)],
) -> Response:
    """Soft-delete an authorized live document, immediately removing read visibility."""
    service.delete(scope, document_id, request.state.correlation_id)
    return Response(status_code=204)
