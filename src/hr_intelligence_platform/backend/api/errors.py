"""Translate application failures to safe public error responses."""

from uuid import UUID

from ..domain import Contract
from ..domain.errors import (
    ApplicationError, AuthenticationRequired, InaccessibleObject, PermissionDenied,
    ProviderUnavailable, UnsupportedMetric, UnsupportedUpload, UploadTooLarge,
    QuestionOverloaded, QuestionDeadlineExceeded,
)


class ErrorResponse(Contract):
    """Public error message and an operator correlation identifier."""

    correlation_id: UUID
    message: str


def public_error(error: ApplicationError, correlation_id: UUID) -> tuple[int, ErrorResponse]:
    """Map a failure to a status and safe payload without exposing exception details."""
    match error:
        case QuestionOverloaded():
            status, message = 429, "Question limit exceeded"
        case QuestionDeadlineExceeded():
            status, message = 504, "Question deadline exceeded"
        case AuthenticationRequired():
            status, message = 401, "Authentication required"
        case PermissionDenied():
            status, message = 403, "Access denied"
        case InaccessibleObject():
            status, message = 404, "Object not found"
        case UnsupportedUpload():
            status, message = 415, "Unsupported upload type"
        case UploadTooLarge():
            status, message = 413, "Upload too large"
        case ProviderUnavailable():
            status, message = 503, "Provider unavailable"
        case UnsupportedMetric():
            status, message = 422, "Unsupported report specification"
        case _:
            status, message = 500, "Request failed"
    return status, ErrorResponse(correlation_id=correlation_id, message=message)
