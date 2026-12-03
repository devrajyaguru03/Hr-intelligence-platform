"""DEV-101 HTTP answers, fresh membership and cancellation with real scoped logins."""

import asyncio
from json import dumps

from fastapi.testclient import TestClient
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
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.blocking import run_blocking
from hr_intelligence_platform.backend.application.cited_answers import CitedQuestionService
from hr_intelligence_platform.backend.domain.identity import VerifiedIdentity
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow
from hr_intelligence_platform.backend.main import create_app

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("change", ["none", "revoked_document", "revoked_membership", "forged_tenant"])
def test_http_answers_use_verified_scope_and_release_pools_before_models(reports, change):
    report_reader, scope, admin, _, reporting_connector = reports
    admin.execute("UPDATE app.identity_memberships SET capabilities=ARRAY['reports:read','documents:read']")
    ref = passage(admin, scope.tenant_id, scope.principal_id, [1, 0, 0],
                  text="Synthetic policy: 20 leave days.")
    with login("hr_retrieval") as retrieval, login("hr_app") as application:
        reader = PostgresPassageReader(retrieval, QueryFake(), PROFILE, PostgresAuditWriter(application))
        identities = PostgresIdentityStore(application)

        class Verifier:
            def verify(self, token):
                return VerifiedIdentity(issuer="https://synthetic.example", subject=str(scope.tenant_id))

        class Synthesizer:
            async def draft(self, question, execution, *, remaining_seconds):
                # Every real source read and its audit transaction has ended.
                for connector in (retrieval, reporting_connector, application):
                    assert connector.pool.get_stats()["pool_available"] == 1
                return dumps({"abstain": False,
                    "document_claims": [{"chunk_id": str(item.chunk_id), "quote": item.excerpt}
                                        for item in execution.document_evidence],
                    "report_claims": [{"report_index": i, "row_index": 0,
                        "spec": report.spec.model_dump(mode="json"), "unit": report.unit,
                        "row": report.rows[0].model_dump(mode="json")}
                        for i, report in enumerate(execution.report_evidence)]})

        workflow = LangGraphQuestionWorkflow(Router("both"),
            DocumentAgent(DocumentModel(responses=[document_call(), draft(ref)]), reader),
            SQLAgent(SQLModel(responses=[sql_call(), final()]), report_reader), identities)
        service = CitedQuestionService(workflow, Synthesizer(), reader, report_reader)
        app = create_app(authentication=AuthenticationService(Verifier(), identities, identities), questions=service)
        if change == "revoked_document":
            admin.execute("UPDATE app.document_acl SET revoked_at=now() WHERE document_id=%s", (ref.document_id,))
        with TestClient(app) as client:
            payload = {"question": "Leave policy and headcount for January 2026?"}
            if change == "forged_tenant":
                payload["tenant_id"] = str(scope.tenant_id)
            response = client.post("/v1/questions", json=payload, headers={"Authorization": "Bearer synthetic"})
            assert response.headers["cache-control"] == "no-store"
            if change == "forged_tenant":
                assert response.status_code == 422
            else:
                assert response.status_code == 200
                assert response.json()["run_id"] == response.headers["x-correlation-id"]
                body = response.json()
                assert body["status"] == ("partial" if change == "revoked_document" else "complete")
                assert bool(body["document_evidence"]) == (change != "revoked_document")
                assert body["report_evidence"][0]["rows"][0]["result"] == "6"
            if change == "revoked_membership":
                admin.execute("UPDATE app.identity_memberships SET revoked_at=now() WHERE tenant_id=%s", (scope.tenant_id,))
                denied = client.post("/v1/questions", json=payload, headers={"Authorization": "Bearer synthetic"})
                assert denied.status_code == 403
        for connector in (retrieval, reporting_connector, application):
            assert connector.pool.get_stats()["pool_available"] == 1


def test_http_disconnect_drains_real_database_checkout(reports):
    from hr_intelligence_platform.backend.api.auth import request_scope
    _, scope, _, _, connector = reports

    async def scenario():
        started = asyncio.Event()
        queue = asyncio.Queue()
        await queue.put({"type": "http.request", "body": b'{"question":"Synthetic?"}', "more_body": False})
        loop = asyncio.get_running_loop()

        def query():
            with connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                conn.execute("SET LOCAL statement_timeout = '200ms'")
                loop.call_soon_threadsafe(started.set)
                conn.execute("SELECT pg_sleep(10)")

        class Service:
            async def ask(self, *args, **kwargs):
                await run_blocking(query)

        async def send(message):
            pass

        app = create_app(questions=Service())
        app.dependency_overrides[request_scope] = lambda: scope
        async with app.router.lifespan_context(app):
            task = asyncio.create_task(app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1", "scheme": "http", "method": "POST", "root_path": "",
                "path": "/v1/questions", "raw_path": b"/v1/questions", "query_string": b"",
                "headers": [(b"content-type", b"application/json")], "client": ("127.0.0.1", 1000),
                "server": ("test", 80)}, queue.get, send))
            await asyncio.wait_for(started.wait(), 2)
            assert app.state.question_admission._active == 1
            await queue.put({"type": "http.disconnect"})
            await asyncio.wait_for(task, 2)
            assert app.state.question_admission._active == 0
            assert connector.pool.get_stats()["pool_available"] == 1
            with connector.pool.connection() as conn:
                assert conn.execute("SELECT nullif(current_setting('app.tenant_id',true),'')").fetchone() == (None,)
                assert conn.execute("SELECT 1").fetchone() == (1,)
    asyncio.run(scenario())
