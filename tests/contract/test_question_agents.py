"""Use the real SDK agents behind the question workflow with synthetic sources."""

import asyncio
from uuid import uuid4

import pytest

from tests.unit.test_document_agent import ScriptedModel as DocumentModel, Reader as DocumentReader, call as doc_call, draft
from tests.unit.test_sql_agent import ScriptedModel as SQLModel, Reader as ReportReader, call as sql_call, final
from tests.unit.test_questions import SCOPE, PASSAGE, Audit, Router
from hr_intelligence_platform.backend.agents.document import DocumentAgent
from hr_intelligence_platform.backend.agents.sql import SQLAgent
from hr_intelligence_platform.backend.application.ask import QuestionService
from hr_intelligence_platform.backend.domain.questions import QuestionCommand
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow


@pytest.mark.parametrize("access", ["allowed", "tenant", "principal", "revoked"])
def test_real_agents_preserve_source_access_contract(access):
    document_reader, report_reader = DocumentReader(SCOPE, (PASSAGE,)), ReportReader(SCOPE)
    scope = SCOPE
    if access in {"tenant", "principal"}:
        scope = scope.model_copy(update={"tenant_id" if access == "tenant" else "principal_id": uuid4()})
    if access == "revoked":
        document_reader.revoked = report_reader.revoked = True
    workflow = LangGraphQuestionWorkflow(Router("both"),
        DocumentAgent(DocumentModel(responses=[doc_call(), draft(PASSAGE)]), document_reader),
        SQLAgent(SQLModel(responses=[sql_call(), final()]), report_reader), Audit())
    result = asyncio.run(QuestionService(workflow).ask(scope,
        QuestionCommand(question="Leave policy and headcount for January 2026")))
    if access == "allowed":
        assert result.status == "complete"
        assert result.document_evidence == (PASSAGE,)
        assert result.report_evidence == (report_reader.result,)
    else:
        assert result.status == "insufficient_evidence"
        assert not result.document_evidence and not result.report_evidence
