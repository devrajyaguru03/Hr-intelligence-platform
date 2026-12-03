"""DEV-100 final answers through real restricted readers and real SDK branches."""

import asyncio
from json import dumps
from uuid import uuid4

import pytest

from test_authorization import login
from test_reporting_catalog import reporting
from test_reports import reports
from test_passage_retrieval import PROFILE, QueryFake, passage
from tests.unit.test_document_agent import ScriptedModel as DocumentModel, call as document_call, draft
from tests.unit.test_sql_agent import ScriptedModel as SQLModel, call as sql_call, final
from tests.unit.test_questions import Router
from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.identity import PostgresIdentityStore
from hr_intelligence_platform.backend.adapters.passages import PostgresPassageReader
from hr_intelligence_platform.backend.agents.document import DocumentAgent
from hr_intelligence_platform.backend.agents.sql import SQLAgent
from hr_intelligence_platform.backend.application.cited_answers import CitedQuestionService
from hr_intelligence_platform.backend.domain.questions import QuestionCommand
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("change", ["none", "revoke_document", "delete_document", "replace_version",
    "revoke_report_membership", "change_report", "wrong_tenant", "report_outage"])
def test_final_answer_rechecks_database_evidence_after_synthesis(reports, change):
    report_reader, scope, admin, other, reporting_connector = reports
    admin.execute("UPDATE app.identity_memberships SET capabilities=ARRAY['reports:read','documents:read']")
    ref = passage(admin, scope.tenant_id, scope.principal_id, [1, 0, 0],
                  text="Synthetic policy: 20 leave days.")
    scope = scope.model_copy(update={"capabilities": frozenset({"reports:read", "documents:read"})})
    if change == "wrong_tenant":
        scope = scope.model_copy(update={"tenant_id": uuid4()})

    class Synthesizer:
        async def draft(self, question, execution, *, remaining_seconds):
            if change == "revoke_document":
                admin.execute("UPDATE app.document_acl SET revoked_at=now() WHERE document_id=%s", (ref.document_id,))
            elif change == "delete_document":
                admin.execute("UPDATE app.documents SET deleted_at=now() WHERE document_id=%s", (ref.document_id,))
            elif change == "replace_version":
                admin.execute("UPDATE app.documents SET active_version_id=NULL WHERE document_id=%s", (ref.document_id,))
            elif change == "revoke_report_membership":
                admin.execute("UPDATE app.identity_memberships SET capabilities=ARRAY['documents:read'] WHERE tenant_id=%s", (scope.tenant_id,))
            elif change == "change_report":
                admin.execute("UPDATE reporting.employees SET ended_on='2026-01-15' WHERE tenant_id=%s", (scope.tenant_id,))
            value = {"abstain": False,
                "document_claims": [{"chunk_id": str(ref.chunk_id), "quote": ref.excerpt}],
                "report_claims": [{"report_index": i, "row_index": 0,
                    "spec": report.spec.model_dump(mode="json"), "unit": report.unit,
                    "row": report.rows[0].model_dump(mode="json")}
                    for i, report in enumerate(execution.report_evidence)]}
            return dumps(value)

    with login("hr_retrieval") as retrieval, login("hr_app") as application:
        reader = PostgresPassageReader(retrieval, QueryFake(), PROFILE, PostgresAuditWriter(application))
        document = DocumentAgent(DocumentModel(responses=[document_call(), draft(ref)]), reader)
        sql = SQLAgent(SQLModel(responses=[sql_call(), final()]), report_reader)
        if change == "report_outage":
            from hr_intelligence_platform.backend.domain.sql_agent import SQLAgentResult
            class Outage:
                async def run(self, scope, question, *, run_id):
                    return SQLAgentResult(run_id=run_id, status="unavailable")
            sql = Outage()
        workflow = LangGraphQuestionWorkflow(Router("both"), document, sql, PostgresIdentityStore(application))
        result = asyncio.run(CitedQuestionService(workflow, Synthesizer(), reader, report_reader).ask(
            scope, QuestionCommand(question="Leave policy and headcount for January 2026?")))
        if change == "none":
            assert result.status == "complete" and result.document_evidence == (ref,)
            assert result.report_evidence[0].rows[0].result == 6
            assert 'headcount: 6 "people"' in result.answer and "2026-01-31" in result.answer
            assert f"version {ref.document_version_id}, page 1" in result.answer
        elif change == "wrong_tenant":
            assert result.status == "insufficient_evidence"
            assert not result.document_evidence and not result.report_evidence
        else:
            assert result.status == "partial" and result.answer.startswith("Partial answer.")
            if change in {"revoke_document", "delete_document", "replace_version"}:
                assert not result.document_evidence and result.report_evidence
                assert "20 leave days" not in result.answer
            else:
                assert result.document_evidence and not result.report_evidence
                assert "headcount: 6" not in result.answer
        for connector in (retrieval, reporting_connector):
            assert connector.pool.get_stats()["pool_available"] == 1
            with connector.pool.connection() as conn:
                assert conn.execute("SELECT nullif(current_setting('app.tenant_id',true),'')").fetchone() == (None,)
