"""Application entry point for the Company Intelligence Platform API."""

from collections.abc import Callable, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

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
        if build_dependencies is None:
            yield
            return
        with (
            open_connector(DatabaseRole.APPLICATION) as application,
            open_connector(DatabaseRole.RETRIEVAL) as retrieval,
            open_connector(DatabaseRole.REPORTING) as reporting,
        ):
            api.state.dependencies = build_dependencies(application, retrieval, reporting)
            try:
                yield
            finally:
                del api.state.dependencies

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
