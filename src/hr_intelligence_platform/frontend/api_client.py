"""Bounded, authenticated HTTP access to the existing company API."""

from contextlib import contextmanager
from collections.abc import Iterator
from typing import TypeVar
from uuid import UUID

import httpx
from pydantic import BaseModel, ValidationError

from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, PageRef
from hr_intelligence_platform.backend.domain.indexing import JobStatus, Submission
from hr_intelligence_platform.backend.domain.questions import QuestionCommand, QuestionOutcome

MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
T = TypeVar("T", bound=BaseModel)


class PageExcerpt(PageRef):
    """An authorized page and its bounded indexed excerpts."""

    chunks: tuple[DocumentEvidence, ...]


class ClientError(Exception):
    """Safe client failure; raw responses and credentials are never retained."""

    def __init__(self, status: int, correlation_id: UUID | None = None) -> None:
        self.status = status
        self.correlation_id = correlation_id
        messages = {401: "Your session expired. Sign in again.",
                    403: "Access denied.", 404: "Item unavailable.",
                    413: "The PDF exceeds the upload limit.",
                    415: "Choose a valid PDF file.", 422: "Check the submitted values.",
                    429: "Too many requests. Please try again later.",
                    503: "The service could not respond. Check that the API and AI provider "
                         "are available, or contact support with the reference below.",
                    504: "The request timed out. Please try again."}
        super().__init__(messages.get(status, "The service is unavailable. Please try again."))


def validate_base_url(value: str) -> str:
    """Validate an operator-controlled API origin; raise safe ValueError if unsafe."""
    try:
        url = httpx.URL(value)
        local = url.host in {"localhost", "127.0.0.1", "::1"}
        if (not url.host or url.username or url.password or url.query or url.fragment
                or url.path not in {"", "/"}
                or not (url.scheme == "https" or (local and url.scheme == "http"))):
            raise ValueError()
    except (httpx.InvalidURL, ValueError):
        raise ValueError("Configure a valid HTTPS API origin (HTTP only on loopback).") from None
    return str(url).rstrip("/")


def validate_pdf(pdf: bytes) -> None:
    """Reject oversized or unsigned uploads before transport; parsing stays in worker."""
    if len(pdf) > MAX_PDF_BYTES:
        raise ClientError(413)
    if not pdf.startswith(b"%PDF-"):
        raise ClientError(415)


class ApiClient:
    """Typed operations over an injected HTTPX client; never retries POST requests."""

    def __init__(self, client: httpx.Client, token: str) -> None:
        """Inject transport and a bounded API access token; raise ClientError if malformed."""
        if not token or not token.isascii() or len(token) > 16384 or any(c.isspace() or ord(c) < 32 for c in token):
            raise ClientError(401)
        self._client = client
        self._token = token

    def _request(self, method: str, path: str, model: type[T], **kwargs: object) -> T:
        try:
            with self._client.stream(method, path,
                    headers={"Authorization": "Bearer " + self._token}, **kwargs) as response:
                correlation = None
                try:
                    correlation = UUID(response.headers.get("X-Correlation-ID", ""))
                except ValueError:
                    pass
                if not 200 <= response.status_code < 300:
                    raise ClientError(response.status_code, correlation)
                body = bytearray()
                for part in response.iter_bytes():
                    if len(body) + len(part) > MAX_RESPONSE_BYTES:
                        raise ClientError(503, correlation)
                    body.extend(part)
                return model.model_validate_json(body)
        except (httpx.HTTPError, ValidationError, UnicodeError):
            raise ClientError(503) from None

    def ask(self, command: QuestionCommand) -> QuestionOutcome:
        """Submit one independently scoped question; raise ClientError on failure."""
        return self._request("POST", "/v1/questions", QuestionOutcome,
                             json=command.model_dump(mode="json"))

    def upload(self, pdf: bytes, document_id: UUID | None = None) -> Submission:
        """Submit bounded bytes under a fixed filename, optionally as a revision."""
        validate_pdf(pdf)
        data = {} if document_id is None else {"document_id": str(document_id)}
        return self._request("POST", "/v1/documents", Submission, data=data,
                             files={"file": ("document.pdf", pdf, "application/pdf")})

    def job(self, job_id: UUID) -> JobStatus:
        """Reauthorize and read a job's current progress."""
        result = self._request("GET", f"/v1/jobs/{job_id}", JobStatus)
        if result.job_id != job_id:
            raise ClientError(503)
        return result

    def page(self, ref: PageRef) -> PageExcerpt:
        """Reauthorize a citation when opened; reject mismatched response coordinates."""
        result = self._request("GET", f"/v1/documents/{ref.document_id}/versions/"
                               f"{ref.document_version_id}/pages/{ref.page}", PageExcerpt)
        if (result.document_id != ref.document_id or
                result.document_version_id != ref.document_version_id or result.page != ref.page
                or not 1 <= len(result.chunks) <= 8
                or any((c.document_id, c.document_version_id, c.page) !=
                       (ref.document_id, ref.document_version_id, ref.page) for c in result.chunks)):
            raise ClientError(503)
        return result


@contextmanager
def connect(base_url: str, token: str) -> Iterator[ApiClient]:
    """Open a request-local client with verified TLS, fixed origin and bounded waits."""
    with httpx.Client(base_url=validate_base_url(base_url),
                      timeout=httpx.Timeout(35, connect=5, pool=5),
                      follow_redirects=False, trust_env=False) as client:
        yield ApiClient(client, token)
