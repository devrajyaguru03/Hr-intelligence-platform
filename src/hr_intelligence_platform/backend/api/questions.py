"""Authenticated question HTTP boundary with bounded admission and cancellation."""

import asyncio
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from .auth import request_scope
from .errors import ErrorResponse
from .question_limits import QuestionAdmission
from ..application.blocking import cancel_and_drain
from ..application.cited_answers import CitedQuestionService
from ..domain.errors import ProviderUnavailable, QuestionDeadlineExceeded
from ..domain.identity import TrustedScope
from ..domain.questions import QuestionCommand, QuestionOutcome


class QuestionRequest(QuestionCommand):
    """A user's question and optional source selection."""


QuestionResponse = QuestionOutcome

router = APIRouter()
MAX_BODY_BYTES = 65536  # Allows JSON escaping of the bounded 8192-byte question.


def question_service(request: Request) -> CitedQuestionService:
    """Return final-answer operations or fail closed when disabled."""
    service = getattr(request.app.state, "questions", None)
    if service is None:
        raise ProviderUnavailable()
    return service


async def _read_command(request: Request) -> QuestionRequest:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        return QuestionRequest.model_validate(json.loads(body.decode("utf-8")))
    except (ValueError, UnicodeError, ValidationError, RecursionError):
        raise RequestValidationError([]) from None


async def _disconnected(request: Request) -> None:
    # The body is already consumed; this task is now the sole receive consumer.
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return


@router.post("/v1/questions", response_model=QuestionResponse, tags=["questions"],
             responses={status: {"model": ErrorResponse} for status in
                        (401, 403, 413, 415, 422, 429, 503, 504)},
             openapi_extra={"requestBody": {"required": True, "content": {
                 "application/json": {"schema": QuestionRequest.model_json_schema()}}}})
async def ask_question(
    request: Request, response: Response,
    scope: Annotated[TrustedScope, Depends(request_scope)],
    service: Annotated[CitedQuestionService, Depends(question_service)],
) -> QuestionOutcome | Response:
    """Publish a verified answer; cancel and drain work on disconnect or deadline.

    Invalid bodies, overload and expiry use stable correlated errors. Identity
    is resolved before reading the bounded body. No client can supply scope.
    """
    admission: QuestionAdmission = request.app.state.question_admission
    deadline: float = request.state.question_deadline
    tasks: list[asyncio.Task] = []
    with admission.enter(scope):
        try:
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError()
            async with asyncio.timeout_at(deadline):
                command = await _read_command(request)
                work = asyncio.create_task(service.ask(scope, command,
                    run_id=request.state.correlation_id, deadline=deadline))
                disconnected = asyncio.create_task(_disconnected(request))
                tasks.extend((work, disconnected))
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if disconnected in done:
                    disconnected.result()
                    return Response(status_code=499)
                result = work.result()
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError()
                # Revalidate injected results before they enter response serialization.
                result = QuestionOutcome.model_validate(result.model_dump(warnings=False))
                if result.run_id != request.state.correlation_id:
                    raise ProviderUnavailable()
                request.state.telemetry_outcome = result.status
                response.headers["Cache-Control"] = "no-store"
                return result
        except TimeoutError:
            raise QuestionDeadlineExceeded() from None
        except ClientDisconnect:
            return Response(status_code=499)
        finally:
            await cancel_and_drain(tasks)
