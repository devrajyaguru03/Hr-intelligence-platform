"""Mixed question execution through actual restricted reporting and retrieval roles."""

import asyncio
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
from hr_intelligence_platform.backend.application.ask import QuestionService
from hr_intelligence_platform.backend.application.blocking import run_blocking
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.domain.errors import PermissionDenied
from hr_intelligence_platform.backend.domain.identity import VerifiedIdentity
from hr_intelligence_platform.backend.domain.questions import QuestionCommand
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("change", ["none", "tenant", "principal", "revoked_document", "revoked_membership"])
def test_mixed_graph_keeps_authorized_evidence_only(reports, change):
    report_reader, report_scope, admin, other, reporting_connector = reports
    admin.execute("UPDATE app.identity_memberships SET capabilities=ARRAY['reports:read','documents:read']")
    ref = passage(admin, report_scope.tenant_id, report_scope.principal_id, [1, 0, 0],
                  text="Synthetic policy: 20 leave days.")
    scope = report_scope.model_copy(update={"capabilities": frozenset({"reports:read", "documents:read"})})
    if change == "tenant":
        scope = scope.model_copy(update={"tenant_id": uuid4()})
    if change == "principal":
        scope = scope.model_copy(update={"principal_id": uuid4()})
    if change == "revoked_document":
        admin.execute("UPDATE app.document_acl SET revoked_at=now() WHERE document_id=%s", (ref.document_id,))
    if change == "revoked_membership":
        admin.execute("UPDATE app.identity_memberships SET revoked_at=now() WHERE tenant_id=%s", (scope.tenant_id,))

    with login("hr_retrieval") as retrieval, login("hr_app") as application:
        if change == "revoked_membership":
            class Verifier:
                def verify(self, token):
                    return VerifiedIdentity(issuer="https://synthetic.example", subject=str(report_scope.tenant_id))
            identities = PostgresIdentityStore(application)
            with pytest.raises(PermissionDenied):
                AuthenticationService(Verifier(), identities, identities).authenticate("synthetic", uuid4())
            return  # Fresh authentication denies access before the workflow starts.
        reader = PostgresPassageReader(retrieval, QueryFake(), PROFILE, PostgresAuditWriter(application))
        document = DocumentAgent(DocumentModel(responses=[document_call(), draft(ref)]), reader)
        sql = SQLAgent(SQLModel(responses=[sql_call(), final()]), report_reader)
        service = QuestionService(LangGraphQuestionWorkflow(Router("both"), document, sql,
            PostgresIdentityStore(application)))
        result = asyncio.run(service.ask(scope, QuestionCommand(
            question="What is the leave policy and headcount for January 2026?")))
        if change == "none":
            assert result.status == "complete"
            assert result.document_evidence == (ref,)
            assert result.report_evidence[0].rows[0].result == 6
        elif change == "revoked_document":
            assert result.status == "partial" and not result.document_evidence
            assert result.report_evidence[0].rows[0].result == 6
        else:
            assert result.status == "insufficient_evidence"
            assert not result.document_evidence and not result.report_evidence
        for connector in (retrieval, reporting_connector):
            assert connector.pool.get_stats()["pool_available"] == 1
            with connector.pool.connection() as conn:
                assert conn.execute("SELECT nullif(current_setting('app.tenant_id',true),'')").fetchone() == (None,)


def test_cancellation_returns_real_database_checkout_before_unwinding(reports):
    _, scope, _, _, connector = reports

    async def execute():
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def query():
            with connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                conn.execute("SET LOCAL statement_timeout = '200ms'")
                loop.call_soon_threadsafe(started.set)
                conn.execute("SELECT pg_sleep(10)")

        task = asyncio.create_task(run_blocking(query))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert connector.pool.get_stats()["pool_available"] == 1
        with connector.pool.connection() as conn:
            assert conn.execute("SELECT nullif(current_setting('app.tenant_id',true),'')").fetchone() == (None,)
            assert conn.execute("SELECT 1").fetchone() == (1,)

    asyncio.run(execute())
