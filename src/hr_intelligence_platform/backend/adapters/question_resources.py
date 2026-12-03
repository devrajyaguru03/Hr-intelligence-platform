"""Explicit question composition with lifespan-owned, cancellable provider clients."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from .model_config import ModelConfig
from .model_resources import open_document_model
from .question_routing import StructuredQuestionRouter
from .question_synthesis import StructuredAnswerSynthesizer
from ..agents.document import DocumentAgent
from ..agents.sql import SQLAgent
from ..application.cited_answers import CitedQuestionService
from ..application.ports import PassageReader, ReportReader, SecurityAudit
from ..graphs.questions import LangGraphQuestionWorkflow


@asynccontextmanager
async def open_question_service(config: ModelConfig, environment: Mapping[str, str], *,
                                passages: PassageReader, reports: ReportReader,
                                audit: SecurityAudit) -> AsyncIterator[CitedQuestionService]:
    """Inject scoped ports and own one native async model for the service lifetime.

    Call only at an entry point with authenticated request scopes. Raise existing
    model configuration failures at startup; close async/sync clients on exit.
    No pools, keys or models enter graph state. Routing, agents and final synthesis
    use the owned Google model. The yielded service returns verified final answers;
    QuestionService remains the separate intermediate evidence-only interface.
    """
    async with open_document_model(config, environment) as model:
        workflow = LangGraphQuestionWorkflow(StructuredQuestionRouter(model),
            DocumentAgent(model, passages), SQLAgent(model, reports), audit)
        yield CitedQuestionService(workflow, StructuredAnswerSynthesizer(model), passages, reports)
