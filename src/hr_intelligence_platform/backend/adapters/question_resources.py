"""Explicit question composition with lifespan-owned, cancellable provider clients."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from .model_config import ModelConfig
from .model_resources import open_document_model
from .question_routing import StructuredQuestionRouter
from ..agents.document import DocumentAgent
from ..agents.sql import SQLAgent
from ..application.ask import QuestionService
from ..application.ports import PassageReader, ReportReader, SecurityAudit
from ..graphs.questions import LangGraphQuestionWorkflow


@asynccontextmanager
async def open_question_service(config: ModelConfig, environment: Mapping[str, str], *,
                                passages: PassageReader, reports: ReportReader,
                                audit: SecurityAudit) -> AsyncIterator[QuestionService]:
    """Inject scoped ports and own one native async model for the service lifetime.

    Call only at an entry point with authenticated request scopes. Raise existing
    model configuration failures at startup; close async/sync clients on exit.
    No pools, keys or models enter graph state. The routing adapter uses Google;
    existing Google-only Deep Agent model composition is preserved.
    """
    async with open_document_model(config, environment) as model:
        workflow = LangGraphQuestionWorkflow(StructuredQuestionRouter(model),
            DocumentAgent(model, passages), SQLAgent(model, reports), audit)
        yield QuestionService(workflow)
