"""Application entry point for the Company Intelligence Platform API."""

from collections.abc import Awaitable, Callable, AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from os import environ
from http import HTTPStatus
import logging
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.concurrency import contextmanager_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

from .adapters.identity import PostgresIdentityStore, validate_identity_database_transport
from .adapters.model_config import model_config_from_environment
from .adapters.model_resources import open_model_resources
from .adapters.oidc import OidcVerifier, oidc_config_from_environment
from .adapters.postgres import DatabaseRole, PostgresConnector
from .adapters.resources import open_connector
from .adapters.audit import PostgresAuditWriter
from .adapters.readiness import PostgresReadiness
from .api.documents import router as documents_router
from .application.ingest import DocumentService
from .application.citations import CitationService
from .application.chunking import CHUNKER_VERSION
from .adapters.documents import PostgresDocumentStore
from .adapters.model_config import ModelConfig
from .api.errors import ErrorResponse, public_error
from .application.auth import AuthenticationService
from .application.ports import (
    AnswerModel, AuditWriter, DocumentWriter, PassageReader, ReadinessProbe, ReportReader,
)
from .domain.errors import ApplicationError, AuthenticationRequired, ProviderUnavailable


@dataclass(frozen=True, slots=True)
class ApiDependencies:
    """Capabilities available to API handlers once adapters are configured."""

    documents: DocumentWriter
    passages: PassageReader
    reports: ReportReader
    model: AnswerModel
    audit: AuditWriter | None = None


type ApiFactory = Callable[[PostgresConnector, PostgresConnector, PostgresConnector], ApiDependencies]


def create_app(build_dependencies: ApiFactory | None = None, *,
               authentication: AuthenticationService | None = None,
               readiness: ReadinessProbe | None = None,
               documents: DocumentService | None = None,
               citations: CitationService | None = None) -> FastAPI:
    """Create the API, opening scoped pools during startup when adapters are supplied."""

    @contextmanager
    def api_resources(api: FastAPI) -> Iterator[None]:
        identity_config = oidc_config_from_environment(environ)
        if identity_config is not None and authentication is None:
            validate_identity_database_transport(environ)
        config = model_config_from_environment(environ, chat=True)
        with ExitStack() as stack:
            models = (
                stack.enter_context(open_model_resources(config, environ, chat=True))
                if config is not None else None
            )
            if models is not None:
                api.state.model_resources = models
                stack.callback(delattr, api.state, "model_resources")
            application = None
            citation_operations = citations
            connectors: tuple[PostgresConnector, ...] = ()
            if build_dependencies is not None:
                application, retrieval, reporting = (
                    stack.enter_context(open_connector(role))
                    for role in (DatabaseRole.APPLICATION, DatabaseRole.RETRIEVAL, DatabaseRole.REPORTING)
                )
                dependencies = build_dependencies(application, retrieval, reporting)
                connectors = (application, retrieval, reporting)
                if dependencies.audit is None:
                    dependencies = replace(dependencies, audit=PostgresAuditWriter(application))
                if models is not None and models.model is not None:
                    dependencies = replace(dependencies, model=models.model)
                api.state.dependencies = dependencies
                stack.callback(delattr, api.state, "dependencies")
                if citation_operations is None:
                    citation_operations = CitationService(dependencies.passages)
            if citation_operations is not None:
                api.state.citations = citation_operations
                stack.callback(delattr, api.state, "citations")
            document_operations = documents
            documents_enabled = environ.get("HR_DOCUMENTS_ENABLED", "0")
            if documents_enabled not in ("0", "1"):
                raise ValueError("HR_DOCUMENTS_ENABLED must be 0 or 1")
            if document_operations is None and documents_enabled == "1":
                try:
                    upload_limit = int(environ.get("HR_UPLOAD_MAX_BYTES", "10485760"))
                    dimensions = int(environ.get("HR_EMBEDDING_DIMENSIONS", "768"))
                    profile = ModelConfig(dimensions=dimensions).profile(CHUNKER_VERSION)
                except ValueError:
                    raise ValueError("Invalid document upload configuration") from None
                if application is None:
                    application = stack.enter_context(open_connector(DatabaseRole.APPLICATION))
                    connectors = (application,)
                store = PostgresDocumentStore(application)
                document_operations = DocumentService(
                    store, store, store, PostgresAuditWriter(application), profile, max_bytes=upload_limit,
                )
            if document_operations is not None:
                api.state.documents = document_operations
                stack.callback(delattr, api.state, "documents")
            service = authentication
            if service is None and identity_config is not None:
                if application is None:
                    application = stack.enter_context(open_connector(DatabaseRole.APPLICATION))
                    connectors = (application,)
                client = stack.enter_context(httpx.Client(
                    timeout=5.0, follow_redirects=False, trust_env=False,
                    limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
                ))
                store = PostgresIdentityStore(application)
                service = AuthenticationService(OidcVerifier(identity_config, client), store, store)
            if service is not None:
                api.state.authentication = service
                stack.callback(delattr, api.state, "authentication")
            api.state.readiness = readiness if readiness is not None else PostgresReadiness(connectors)
            stack.callback(delattr, api.state, "readiness")
            yield

    @asynccontextmanager
    async def lifespan(api: FastAPI) -> AsyncIterator[None]:
        # Starlette bounds synchronous work with its thread capacity limiter;
        # pool startup/shutdown must not block the API event loop either.
        async with contextmanager_in_threadpool(api_resources(api)):
            yield

    api = FastAPI(
        title="Company Intelligence Platform",
        version="0.1.0",
        description="Evidence-grounded answers over authorized company data.",
        lifespan=lifespan,
    )
    api.include_router(documents_router)
    api.add_api_route("/health", health_check, methods=["GET"], tags=["health"])
    api.add_api_route("/ready", readiness_check, methods=["GET"], tags=["health"])
    api.add_exception_handler(ApplicationError, handle_error)
    api.add_exception_handler(RequestValidationError, handle_invalid_request)
    api.add_exception_handler(HTTPException, handle_http_error)

    @api.middleware("http")
    async def correlate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """Generate a server-owned correlation ID shared by audit and safe errors."""
        request.state.correlation_id = uuid4()
        try:
            response = await call_next(request)
        except Exception:
            # Do not propagate private exceptions to server error logging.
            payload = ErrorResponse(correlation_id=request.state.correlation_id, message="Request failed")
            response = JSONResponse(payload.model_dump(mode="json"), status_code=500)
        response.headers["X-Correlation-ID"] = str(request.state.correlation_id)
        _log_outcome(request.state.correlation_id, response.status_code)
        return response

    return api


def _log_outcome(correlation_id: UUID, status_code: int) -> bool:
    # Optional operational telemetry must not disrupt requests. Durable audit
    # writes have a separate fail-closed contract and are never handled here.
    try:
        logging.getLogger(__name__).info("api_request", extra={
            "correlation_id": str(correlation_id), "status_code": status_code,
            "outcome": "failed" if status_code >= 500 else (
                "denied" if status_code >= 400 else "allowed"
            ),
        })
    except Exception:
        return False
    return True


async def handle_error(request: Request, error: Exception) -> JSONResponse:
    """Return a safe application error response using the request's correlation ID."""
    if not isinstance(error, ApplicationError):
        raise error
    status, payload = public_error(error, request.state.correlation_id)
    headers = {"WWW-Authenticate": "Bearer"} if isinstance(error, AuthenticationRequired) else None
    return JSONResponse(payload.model_dump(mode="json"), status_code=status, headers=headers)


async def handle_invalid_request(request: Request, error: Exception) -> JSONResponse:
    """Return a correlated validation failure without echoing user-supplied values."""
    payload = ErrorResponse(correlation_id=request.state.correlation_id, message="Invalid request")
    return JSONResponse(payload.model_dump(mode="json"), status_code=422)


async def handle_http_error(request: Request, error: Exception) -> JSONResponse:
    """Sanitize framework errors, including unknown paths and unsupported methods."""
    if not isinstance(error, HTTPException):
        raise error
    try:
        message = HTTPStatus(error.status_code).phrase
    except ValueError:
        message = "Request failed"
    if error.status_code == 404:
        message = "Object not found"
    payload = ErrorResponse(correlation_id=request.state.correlation_id, message=message)
    # Preserve the router's method negotiation without forwarding arbitrary headers.
    allow = (error.headers or {}).get("Allow", "")
    methods = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
    headers = {"Allow": allow} if allow and set(allow.split(", ")) <= methods else None
    return JSONResponse(payload.model_dump(mode="json"), status_code=error.status_code, headers=headers)


def readiness_check(request: Request) -> dict[str, str]:
    """Check required database capabilities; raise ProviderUnavailable when unready."""
    probe: ReadinessProbe | None = getattr(request.app.state, "readiness", None)
    if probe is None:
        raise ProviderUnavailable()
    probe.check()
    return {"status": "ready"}


async def health_check() -> dict[str, str]:
    """Report that the API process is responding."""
    return {"status": "ok"}


app = create_app()
