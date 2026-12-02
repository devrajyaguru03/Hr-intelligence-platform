"""Application entry point for the Company Intelligence Platform API."""

from collections.abc import Awaitable, Callable, AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from os import environ
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.concurrency import contextmanager_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from .adapters.identity import PostgresIdentityStore, validate_identity_database_transport
from .adapters.model_config import model_config_from_environment
from .adapters.model_resources import open_model_resources
from .adapters.oidc import OidcVerifier, oidc_config_from_environment
from .adapters.postgres import DatabaseRole, PostgresConnector
from .adapters.resources import open_connector
from .api.errors import ErrorResponse, public_error
from .application.auth import AuthenticationService
from .application.ports import AnswerModel, DocumentWriter, PassageReader, ReportReader
from .domain.errors import ApplicationError, AuthenticationRequired


@dataclass(frozen=True, slots=True)
class ApiDependencies:
    """Capabilities available to API handlers once adapters are configured."""

    documents: DocumentWriter
    passages: PassageReader
    reports: ReportReader
    model: AnswerModel


type ApiFactory = Callable[[PostgresConnector, PostgresConnector, PostgresConnector], ApiDependencies]


def create_app(build_dependencies: ApiFactory | None = None, *,
               authentication: AuthenticationService | None = None) -> FastAPI:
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
            if build_dependencies is not None:
                application, retrieval, reporting = (
                    stack.enter_context(open_connector(role))
                    for role in (DatabaseRole.APPLICATION, DatabaseRole.RETRIEVAL, DatabaseRole.REPORTING)
                )
                dependencies = build_dependencies(application, retrieval, reporting)
                if models is not None and models.model is not None:
                    dependencies = replace(dependencies, model=models.model)
                api.state.dependencies = dependencies
                stack.callback(delattr, api.state, "dependencies")
            service = authentication
            if service is None and identity_config is not None:
                if application is None:
                    application = stack.enter_context(open_connector(DatabaseRole.APPLICATION))
                client = stack.enter_context(httpx.Client(
                    timeout=5.0, follow_redirects=False, trust_env=False,
                    limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
                ))
                store = PostgresIdentityStore(application)
                service = AuthenticationService(OidcVerifier(identity_config, client), store, store)
            if service is not None:
                api.state.authentication = service
                stack.callback(delattr, api.state, "authentication")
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
    api.add_api_route("/health", health_check, methods=["GET"], tags=["health"])
    api.add_exception_handler(ApplicationError, handle_error)
    api.add_exception_handler(RequestValidationError, handle_invalid_request)

    @api.middleware("http")
    async def correlate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """Generate a server-owned correlation ID shared by audit and safe errors."""
        request.state.correlation_id = uuid4()
        response = await call_next(request)
        response.headers["X-Correlation-ID"] = str(request.state.correlation_id)
        return response

    return api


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


async def health_check() -> dict[str, str]:
    """Report that the API process is responding."""
    return {"status": "ok"}


app = create_app()
