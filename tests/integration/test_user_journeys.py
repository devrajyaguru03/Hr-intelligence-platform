"""DEV-103 screens → HTTP contracts → restricted storage → isolated PDF worker.

Provider responses and identity verification are controlled in-process. These
checks exercise real SDK agents, not a deployed browser or live OIDC provider.
"""

from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from json import dumps, loads
from pathlib import Path
import os
from re import split
import sys
from uuid import UUID

from fastapi.testclient import TestClient
import httpx
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import psycopg
import pytest
from streamlit.testing.v1 import AppTest

from test_authorization import login
from test_reporting_catalog import reporting
from tests.unit.test_document_agent import ScriptedModel, call as document_call
from tests.unit.test_sql_agent import ScriptedModel as SQLModel, call as sql_call, final
from tests.unit.test_questions import Router
from evals.fixtures import ROOT
from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.documents import PostgresDocumentStore
from hr_intelligence_platform.backend.adapters.identity import PostgresIdentityStore
from hr_intelligence_platform.backend.adapters.jobs import PostgresJobStore
from hr_intelligence_platform.backend.adapters.passages import PostgresPassageReader
from hr_intelligence_platform.backend.adapters.pdf_extraction import BoundedPdfExtractor
from hr_intelligence_platform.backend.adapters.reports import PostgresReportReader
from hr_intelligence_platform.backend.adapters.tokenization import GoogleTokenizer
from hr_intelligence_platform.backend.agents.document import DocumentAgent
from hr_intelligence_platform.backend.agents.sql import SQLAgent
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.chunking import CHUNKER_VERSION, PageChunker
from hr_intelligence_platform.backend.application.citations import CitationService
from hr_intelligence_platform.backend.application.cited_answers import CitedQuestionService
from hr_intelligence_platform.backend.application.ingest import DocumentService
from hr_intelligence_platform.backend.domain.errors import AuthenticationRequired, ProviderUnavailable
from hr_intelligence_platform.backend.domain.evidence import PageRef
from hr_intelligence_platform.backend.domain.document_agent import DocumentAgentResult
from hr_intelligence_platform.backend.domain.identity import TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile, Submission
from hr_intelligence_platform.backend.domain.questions import QuestionExecution, QuestionOutcome
from hr_intelligence_platform.backend.domain.sql_agent import SQLAgentResult
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow
from hr_intelligence_platform.backend.main import create_app
from hr_intelligence_platform.backend.worker import WorkerDependencies, process_next
from hr_intelligence_platform.frontend.api_client import ApiClient, ClientError
from hr_intelligence_platform.frontend.session import Session

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(sys.platform != "linux", reason="Requires isolated Linux PDF worker")]
PROFILE = IndexingProfile(model="synthetic-dev103", dimensions=3, chunker_version=CHUNKER_VERSION)
SCREEN = """
import streamlit as st
from hr_intelligence_platform.frontend.views import ask_view, documents_view
view = st.radio('View', ['Documents', 'Ask'])
if view == 'Documents':
    documents_view(st.session_state['api'], st.session_state['company'])
else:
    ask_view(st.session_state['api'], st.session_state['company'])
"""


class Embeddings:
    """Supply compatible synthetic vectors for upload and question paths."""

    def embed(self, profile: IndexingProfile, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """Return one fixed vector per text without network access."""
        assert profile == PROFILE
        return tuple((1.0, 0.0, 0.0) for _ in texts)

    def embed_query(self, profile: IndexingProfile, query: str) -> tuple[float, ...]:
        """Return the matching query vector without network access."""
        assert profile == PROFILE
        return (1.0, 0.0, 0.0)


def policy_statement(text: str) -> str:
    """Select the fixture's leave entitlement, falling back to its first statement."""
    statements = [item.strip() for item in split(r"(?<=[.!?])\s+", text) if item.strip()]
    return next((item for item in statements if item.startswith("Employees receive")), statements[0])


class ExtractiveModel(ScriptedModel):
    """Select only evidence returned by the real document tool during this run."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if isinstance(messages[-1], ToolMessage):
            evidence = loads(messages[-1].content)["untrusted_evidence"]
            message = AIMessage(content=dumps({"abstain": not evidence, "claims": [
                {"chunk_id": item["chunk_id"], "quote": policy_statement(item["excerpt"])}
                for item in evidence]}))
        else:
            message = document_call()
        return ChatResult(generations=[ChatGeneration(message=message)])


class FailingSQLModel(SQLModel):
    """Inject a provider outage inside the real SDK model boundary."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise ProviderUnavailable("synthetic-private-provider-detail")


class Synthesizer:
    """Select authorized evidence; production verification still checks the draft."""

    async def draft(self, question: str, execution: QuestionExecution, *, remaining_seconds: float) -> str:
        """Return selections from the current execution, never invented evidence."""
        return dumps({"abstain": False, "document_claims": [
            {"chunk_id": str(item.chunk_id), "quote": policy_statement(item.excerpt)}
            for item in execution.document_evidence], "report_claims": [
            {"report_index": index, "row_index": 0, "spec": report.spec.model_dump(mode="json"),
             "unit": report.unit, "row": report.rows[0].model_dump(mode="json")}
            for index, report in enumerate(execution.report_evidence)]})


@dataclass
class Journey:
    """Own the per-test controls; no credentials or results are shared across tests."""

    admin: psycopg.Connection
    scope: TrustedScope
    other: UUID
    server: TestClient
    api: ApiClient
    foreign_api: ApiClient
    jobs: PostgresJobStore
    chunker: PageChunker
    sql_unavailable: bool = False

    def screen(self, *, foreign: bool = False) -> AppTest:
        """Create a private screen session over the real typed HTTP client."""
        app = AppTest.from_string(SCREEN, default_timeout=30)
        app.session_state["api"] = self.foreign_api if foreign else self.api
        app.session_state["company"] = Session()
        app.run()
        assert not app.exception
        return app

    def work(self) -> str:
        """Claim and process one durable job using the real isolated PDF parser."""
        return process_next(WorkerDependencies(self.jobs, Embeddings()), self.jobs,
                            BoundedPdfExtractor(), self.chunker)


@pytest.fixture
def journey(reporting: tuple[psycopg.Connection, UUID, UUID, UUID]) -> Iterator[Journey]:
    """Compose real API/worker services with actual runtime roles and synthetic providers."""
    admin, tenant, other, principal = reporting
    admin.execute("UPDATE app.identity_memberships SET capabilities="
                  "ARRAY['documents:read','documents:write','reports:read']")
    # Distinct totals expose accidental cross-tenant report reuse.
    admin.execute("INSERT INTO reporting.employees VALUES "
                  "(%s,gen_random_uuid(),'2026-01-01',NULL,'Engineering','Pune')", (other,))
    scope = TrustedScope(tenant_id=tenant, principal_id=principal,
                         capabilities={"documents:read", "documents:write", "reports:read"})
    tokenizer_path = os.getenv("HR_TEST_TOKENIZER_PATH")
    if not tokenizer_path:
        pytest.fail("Provision HR_TEST_TOKENIZER_PATH for complete journey checks")
    with ExitStack() as stack:
        application, ingestion, retrieval, reporting_connector = (
            stack.enter_context(login(role)) for role in
            ("hr_app", "hr_ingest", "hr_retrieval", "hr_reporting"))
        audit = PostgresAuditWriter(application)
        identities = PostgresIdentityStore(application)
        passages = PostgresPassageReader(retrieval, Embeddings(), PROFILE, audit)
        reports = PostgresReportReader(reporting_connector, audit)
        documents = PostgresDocumentStore(application)

        class Verifier:
            def verify(self, token: str) -> VerifiedIdentity:
                """Map synthetic test tokens only; real OIDC verification is outside this harness."""
                subjects = {"synthetic-a": tenant, "synthetic-b": other}
                if token not in subjects:
                    raise AuthenticationRequired()
                return VerifiedIdentity(issuer="https://synthetic.example", subject=str(subjects[token]))

        class Documents:
            async def run(self, scope: TrustedScope, question: str, *, run_id: UUID) -> DocumentAgentResult:
                """Build a fresh real document agent so results cannot cross runs."""
                return await DocumentAgent(ExtractiveModel(responses=[]), passages).run(
                    scope, question, run_id=run_id)

        class SQL:
            async def run(self, scope: TrustedScope, question: str, *, run_id: UUID) -> SQLAgentResult:
                """Build a fresh SQL agent with a controlled success or provider failure."""
                model = (FailingSQLModel(responses=[]) if result.sql_unavailable else
                         SQLModel(responses=[sql_call(), final()]))
                return await SQLAgent(model, reports).run(scope, question, run_id=run_id)

        workflow = LangGraphQuestionWorkflow(Router("both"), Documents(), SQL(), identities)
        app = create_app(authentication=AuthenticationService(Verifier(), identities, identities),
            documents=DocumentService(documents, documents, documents, audit, PROFILE),
            citations=CitationService(passages),
            questions=CitedQuestionService(workflow, Synthesizer(), passages, reports))
        server = stack.enter_context(TestClient(app))

        def handle(request: httpx.Request) -> httpx.Response:
            response = server.request(request.method, request.url.path,
                content=request.read(), headers=dict(request.headers))
            return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))

        http = stack.enter_context(httpx.Client(base_url="https://api.test",
            transport=httpx.MockTransport(handle), timeout=35, trust_env=False))
        result = Journey(admin, scope, other, server, ApiClient(http, "synthetic-a"),
            ApiClient(http, "synthetic-b"), PostgresJobStore(ingestion),
            PageChunker(GoogleTokenizer(Path(tokenizer_path))))
        yield result
        assert server.get("/health").json() == {"status": "ok"}
        for connector in (application, ingestion, retrieval, reporting_connector):
            with connector.pool.connection() as connection:
                assert connection.execute("SELECT nullif(current_setting('app.tenant_id',true),''), "
                    "nullif(current_setting('app.principal_id',true),'')").fetchone() == (None, None)


def upload(app: AppTest, asset: str, document_id: UUID | None = None) -> Submission:
    """Submit the actual upload widgets and return their retained job identifiers."""
    app.radio[0].set_value("Documents").run()
    app.file_uploader[0].upload("../../synthetic.pdf", (ROOT / "pdfs" / asset).read_bytes(), "application/pdf")
    app.text_input[0].input(str(document_id) if document_id else "")
    app.button[0].click().run()
    assert not app.exception and not app.error
    return app.session_state["company"].submission


def ask(app: AppTest, mode: str = "document") -> QuestionOutcome:
    """Submit a question through screen widgets and return its verified outcome."""
    app.radio[0].set_value("Ask").run()
    app.text_area[0].input("Leave policy and headcount for January 2026?")
    app.selectbox[0].set_value(mode)
    app.button[0].click().run()
    assert not app.exception and not app.error
    return app.session_state["company"].answer


def test_upload_worker_cited_answer_replacement_and_revoked_navigation(
    journey: Journey, caplog: pytest.LogCaptureFixture,
) -> None:
    """Preserve publication and authorization guarantees across complete screen journeys."""
    app, foreign = journey.screen(), journey.screen(foreign=True)
    first = upload(app, "aster_leave_v1.pdf")
    assert upload(app, "aster_leave_v1.pdf") == first
    assert journey.admin.execute("SELECT count(*) FROM app.ingest_jobs WHERE version_id=%s",
                                 (first.version_id,)).fetchone() == (1,)
    assert journey.api.job(first.job_id).state == "queued"
    assert journey.work() == "complete"
    app.session_state["company"].next_poll = 0
    app.run()
    assert app.success[0].value == "The document is ready."
    assert app.session_state["company"].progress.indexed_chunks > 0
    foreign_upload = upload(foreign, "birch_leave_v1.pdf")
    assert journey.work() == "complete"
    own, theirs = ask(app), ask(foreign)
    assert own.status == theirs.status == "complete"
    assert "12 days" in own.answer and "24 days" not in own.answer
    assert "24 days" in theirs.answer and "12 days" not in theirs.answer
    assert {e.document_id for e in own.document_evidence} == {first.document_id}
    assert {e.document_id for e in theirs.document_evidence} == {foreign_upload.document_id}
    old = PageRef.model_validate(own.document_evidence[0].model_dump(include={
        "document_id", "document_version_id", "page"}))
    app.button[1].click().run()
    assert not app.exception and not app.error
    for operation in (lambda: journey.foreign_api.page(old),
                      lambda: journey.foreign_api.job(first.job_id),
                      lambda: journey.foreign_api.upload((ROOT / "pdfs/aster_leave_v2.pdf").read_bytes(), first.document_id)):
        with pytest.raises(ClientError) as denied:
            operation()
        assert denied.value.status == 404 and denied.value.correlation_id

    failed = upload(app, "malformed.pdf", first.document_id)
    assert journey.work() == "failed"
    assert journey.api.job(failed.job_id).reason == "invalid_pdf"
    assert journey.api.page(old).chunks
    assert {e.document_version_id for e in ask(app).document_evidence} == {first.version_id}
    second = upload(app, "aster_leave_v2.pdf", first.document_id)
    assert journey.api.page(old).chunks  # Prior version remains available while replacement is queued.
    assert second.document_id == first.document_id and second.version_id != first.version_id
    assert journey.work() == "complete"
    with pytest.raises(ClientError) as replaced:
        journey.api.page(old)
    assert replaced.value.status == 404
    current = ask(app)
    assert current.status == "complete"
    assert "18 days" in current.answer and "12 days" not in current.answer
    assert {e.document_version_id for e in current.document_evidence} == {second.version_id}
    journey.admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() "
                          "WHERE tenant_id=%s AND document_id=%s", (journey.scope.tenant_id, first.document_id))
    app.button[1].click().run()
    assert not app.exception
    assert app.session_state["company"].answer is None
    assert app.error[0].value == "Item unavailable."
    assert current.answer not in [item.value for item in app.text]
    assert ask(app).status == "insufficient_evidence"
    assert ask(foreign).status == "complete"
    assert "synthetic-private-provider-detail" not in caplog.text


def test_reporting_mixed_provider_failure_and_session_isolation(
    journey: Journey, caplog: pytest.LogCaptureFixture,
) -> None:
    """Keep exact tenant totals isolated and visibly label a failed mixed branch."""
    app, foreign = journey.screen(), journey.screen(foreign=True)
    upload(app, "aster_leave_v1.pdf")
    assert journey.work() == "complete"
    own, theirs = ask(app, "sql"), ask(foreign, "sql")
    assert own.status == theirs.status == "complete"
    assert own.report_evidence[0].rows[0].result == 6
    assert theirs.report_evidence[0].rows[0].result == 7
    complete = ask(app, "both")
    assert complete.status == "complete" and complete.document_evidence and complete.report_evidence
    rendered = " ".join(item.value for item in app.text)
    assert "people" in rendered and "2026-01-31" in rendered
    journey.sql_unavailable = True
    partial = ask(app, "both")
    assert partial.status == "partial" and partial.document_evidence and not partial.report_evidence
    assert "Partial" in app.subheader[0].value
    assert "Try the question again later" in app.info[0].value
    failure_screen = " ".join(item.value for items in (app.text, app.warning, app.error, app.info)
                              for item in items)
    assert "synthetic-private-provider-detail" not in failure_screen + partial.answer + caplog.text
    assert foreign.session_state["company"].answer == theirs
    journey.sql_unavailable = False
    assert ask(app, "both").status == "complete"
    journey.admin.execute("UPDATE app.identity_memberships SET revoked_at=clock_timestamp() WHERE tenant_id=%s",
                          (journey.scope.tenant_id,))
    app.button[0].click().run()
    assert not app.exception and app.session_state["company"].answer is None
    assert app.error[0].value == "Access denied."
    assert ask(foreign, "sql").report_evidence[0].rows[0].result == 7
    for headers in ({}, {"Authorization": "Bearer expired-synthetic"}):
        response = journey.server.get("/v1/jobs/00000000-0000-0000-0000-000000000001", headers=headers)
        assert response.status_code == 401
        assert UUID(response.headers["X-Correlation-ID"])


@pytest.mark.parametrize("asset,reason,action", [
    ("image_only.pdf", "image_only", "searchable PDF"),
    ("malformed.pdf", "invalid_pdf", "Export a fresh PDF"),
    ("encrypted.pdf", "encrypted", "unencrypted PDF"),
])
def test_worker_terminal_failure_reaches_screen_without_private_details(
    journey: Journey, asset: str, reason: str, action: str,
) -> None:
    """Render safe next steps after real parser rejection without publishing text."""
    app = journey.screen()
    submission = upload(app, asset)
    assert journey.work() == "failed"
    app.session_state["company"].next_poll = 0
    app.run()
    assert not app.exception
    progress = app.session_state["company"].progress
    assert progress.state == "failed" and progress.reason == reason
    assert action in app.info[0].value
    assert any(str(submission.job_id) in item.value for item in app.caption)
    assert ask(app).status == "insufficient_evidence"
