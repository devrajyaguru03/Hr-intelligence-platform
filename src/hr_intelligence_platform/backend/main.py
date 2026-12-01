"""Application entry point for the Company Intelligence Platform API."""

from collections.abc import Callable, AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from os import environ
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .adapters.model_config import model_config_from_environment
from .adapters.model_resources import open_model_resources
from .adapters.postgres import DatabaseRole, PostgresConnector
from .adapters.resources import open_connector
from .api.errors import ErrorResponse, public_error
from .application.ports import AnswerModel, DocumentWriter, PassageReader, ReportReader
from .domain.errors import ApplicationError


@dataclass(frozen=True, slots=True)
class ApiDependencies:
    """Capabilities available to API handlers once adapters are configured."""

    documents: DocumentWriter
    passages: PassageReader
    reports: ReportReader
    model: AnswerModel


type ApiFactory = Callable[[PostgresConnector, PostgresConnector, PostgresConnector], ApiDependencies]


def create_app(build_dependencies: ApiFactory | None = None) -> FastAPI:
    """Create the API, opening scoped pools during startup when adapters are supplied."""

    @asynccontextmanager
    async def lifespan(api: FastAPI) -> AsyncIterator[None]:
        config = model_config_from_environment(environ, chat=True)
        with ExitStack() as stack:
            models = (
                stack.enter_context(open_model_resources(config, environ, chat=True))
                if config is not None else None
            )
            if models is not None:
                api.state.model_resources = models
                stack.callback(delattr, api.state, "model_resources")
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
    return api


async def handle_error(request: Request, error: Exception) -> JSONResponse:
    """Return a safe application error response with a fresh correlation identifier."""
    if not isinstance(error, ApplicationError):
        raise error
    status, payload = public_error(error, uuid4())
    return JSONResponse(payload.model_dump(mode="json"), status_code=status)


async def handle_invalid_request(request: Request, error: Exception) -> JSONResponse:
    """Return a correlated validation failure without echoing user-supplied values."""
    payload = ErrorResponse(correlation_id=uuid4(), message="Invalid request")
    return JSONResponse(payload.model_dump(mode="json"), status_code=422)


async def health_check() -> dict[str, str]:
    """Report that the API process is responding."""
    return {"status": "ok"}


app = create_app()
