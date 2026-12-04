"""Disposable two-tenant API/worker environment; never attach to an application database."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from os import environ
from typing import Self
from uuid import UUID, uuid5

from fastapi.testclient import TestClient
import httpx
import psycopg

from evals.fixtures import ROOT, Case, FixtureSet
from evals.release_runner import PageKey, WorkerCheck
from evals.scripted import ScriptedDocuments, ScriptedReports, ScriptedRouter, ScriptedSynthesizer, SyntheticEmbeddings
from evals.usage import TokenPrice, UsageLedger
from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.documents import PostgresDocumentStore
from hr_intelligence_platform.backend.adapters.identity import PostgresIdentityStore
from hr_intelligence_platform.backend.adapters.jobs import PostgresJobStore
from hr_intelligence_platform.backend.adapters.passages import PostgresPassageReader
from hr_intelligence_platform.backend.adapters.pdf_extraction import BoundedPdfExtractor
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
from hr_intelligence_platform.backend.adapters.reports import PostgresReportReader
from hr_intelligence_platform.backend.adapters.resources import open_connector
from hr_intelligence_platform.backend.adapters.tokenization import GoogleTokenizer
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.chunking import CHUNKER_VERSION, PageChunker
from hr_intelligence_platform.backend.application.citations import CitationService
from hr_intelligence_platform.backend.application.cited_answers import CitedQuestionService
from hr_intelligence_platform.backend.application.ingest import DocumentService
from hr_intelligence_platform.backend.application.ports import AnswerSynthesizer, DocumentBranch, QuestionRouter, SQLBranch
from hr_intelligence_platform.backend.domain.errors import AuthenticationRequired
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, PageRef
from hr_intelligence_platform.backend.domain.identity import TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile, Submission
from hr_intelligence_platform.backend.domain.questions import QuestionOutcome
from hr_intelligence_platform.backend.domain.sql_agent import SQLAgentResult
from hr_intelligence_platform.backend.graphs.questions import LangGraphQuestionWorkflow
from hr_intelligence_platform.backend.main import create_app
from hr_intelligence_platform.backend.worker import WorkerDependencies, process_next
from hr_intelligence_platform.frontend.api_client import ApiClient

ISSUER = "https://synthetic.example"
PROFILE = IndexingProfile(model="synthetic-dev105", dimensions=3, chunker_version=CHUNKER_VERSION)


class FaultableSQL:
    """Inject a synthetic timeout without changing permissions or real provider state."""

    def __init__(self, delegate: SQLBranch) -> None:
        """Inject the actual SQL agent used outside timeout cases."""
        self._delegate = delegate
        self.timeout = False
        self.failure_status = "timeout"

    async def run(self, scope: TrustedScope, question: str, *, run_id: UUID) -> SQLAgentResult:
        """Return the explicitly configured branch outage or invoke the real agent."""
        if self.timeout:
            return SQLAgentResult(run_id=run_id, status=self.failure_status)
        return await self._delegate.run(scope, question, run_id=run_id)


@dataclass(frozen=True)
class QuestionComponents:
    """Injected model-facing capabilities; the environment owns no provider credentials."""

    router: QuestionRouter
    document: DocumentBranch
    sql: SQLBranch
    synthesizer: AnswerSynthesizer


class RecordingPassages:
    """Capture actual search order while preserving the reader's authorization checks."""

    def __init__(self, delegate: PostgresPassageReader) -> None:
        """Inject the real reader and initialize run-local ranking."""
        self._delegate = delegate
        self.ranking: tuple[DocumentEvidence, ...] | None = None

    def search(self, scope: TrustedScope, query: str, k: int) -> tuple[DocumentEvidence, ...]:
        """Return real authorized results and retain the first search's top five."""
        result = self._delegate.search(scope, query, k)
        if self.ranking is None:
            self.ranking = result[:5]
        return result

    def page(self, scope: TrustedScope, ref: PageRef) -> tuple[DocumentEvidence, ...]:
        """Reauthorize page navigation through the original adapter."""
        return self._delegate.page(scope, ref)


class SyntheticVerifier:
    """Test-only identity boundary using fixed fictional principal tokens."""

    def __init__(self, subjects: dict[str, UUID]) -> None:
        """Inject only the explicitly provisioned synthetic identities."""
        self._subjects = subjects

    def verify(self, token: str) -> VerifiedIdentity:
        """Reject missing/expired/unknown identities without reading real credentials."""
        if token not in self._subjects:
            raise AuthenticationRequired()
        return VerifiedIdentity(issuer=ISSUER, subject=str(self._subjects[token]))


class PostgresSuiteEnvironment:
    """Compose real API, restricted stores and worker against a fresh test database.

    Administrative access is used solely to provision fictional source records.
    API and worker operations use their four separate least-privilege logins.
    An already migrated, empty, randomly named hr_test_<32 hex> database is required.
    """

    def __init__(self, fixtures: FixtureSet, admin: psycopg.Connection, tokenizer: Path, *,
                 components: Callable[[RecordingPassages, PostgresReportReader], QuestionComponents] | None = None,
                 live_config: ModelConfig | None = None, price: TokenPrice | None = None) -> None:
        """Inject disposable storage and optional real model components; reject unsafe targets."""
        from re import fullmatch

        if not fullmatch(r"hr_test_[0-9a-f]{32}", admin.info.dbname):
            raise ValueError("A disposable test database is required")
        if admin.execute("SELECT EXISTS(SELECT 1 FROM app.identity_memberships) OR "
                         "EXISTS(SELECT 1 FROM app.documents) OR EXISTS(SELECT 1 FROM reporting.employees)").fetchone()[0]:
            raise ValueError("A fresh empty test database is required")
        self._fixtures, self._admin, self._tokenizer = fixtures, admin, tokenizer
        self._factory = components
        if components is not None and live_config is not None:
            raise ValueError("Choose injected components or live model configuration")
        self._live_config = live_config
        self.usage = UsageLedger(price)
        self._stack = ExitStack()
        self._versions: dict[UUID, UUID] = {}
        self._checks: tuple[WorkerCheck, ...] = ()
        self._scripted_sql: ScriptedReports | None = None

    def __enter__(self) -> Self:
        """Own all pools/transports; clean up even if fixture setup fails."""
        try:
            connectors = {role: self._stack.enter_context(open_connector(role)) for role in DatabaseRole}
            for connector in connectors.values():
                with connector.pool.connection() as connection:
                    if connection.info.dbname != self._admin.info.dbname:
                        raise ValueError("Runtime logins must target the disposable test database")
            app_connector = connectors[DatabaseRole.APPLICATION]
            identities = PostgresIdentityStore(app_connector)
            audit = PostgresAuditWriter(app_connector)
            embeddings = SyntheticEmbeddings()
            self.passages = RecordingPassages(PostgresPassageReader(
                connectors[DatabaseRole.RETRIEVAL], embeddings, PROFILE, audit))
            reports = PostgresReportReader(connectors[DatabaseRole.REPORTING], audit)
            live_model = None
            if self._live_config is not None:
                from hr_intelligence_platform.backend.adapters.model_resources import open_google_chat
                from hr_intelligence_platform.backend.adapters.question_routing import StructuredQuestionRouter
                from hr_intelligence_platform.backend.adapters.question_synthesis import StructuredAnswerSynthesizer
                from hr_intelligence_platform.backend.agents.document import DocumentAgent
                from hr_intelligence_platform.backend.agents.sql import SQLAgent

                transport = self._stack.enter_context(open_google_chat(self._live_config, environ))
                live_model = transport.model
                callbacks = (self.usage,)
                sql = SQLAgent(live_model, reports, callbacks=callbacks)
                self._fault_sql = FaultableSQL(sql)
                components = QuestionComponents(StructuredQuestionRouter(live_model, callbacks=callbacks),
                    DocumentAgent(live_model, self.passages, callbacks=callbacks), self._fault_sql,
                    StructuredAnswerSynthesizer(live_model, callbacks=callbacks))
            elif self._factory is None:
                self._scripted_sql = ScriptedReports(reports)
                components = QuestionComponents(ScriptedRouter(), ScriptedDocuments(self.passages),
                                                self._scripted_sql, ScriptedSynthesizer())
            else:
                components = self._factory(self.passages, reports)
            store = PostgresDocumentStore(app_connector)
            subjects = self._seed_identities()
            workflow = LangGraphQuestionWorkflow(components.router, components.document, components.sql, identities)
            application = create_app(authentication=AuthenticationService(SyntheticVerifier(subjects), identities, identities),
                documents=DocumentService(store, store, store, audit, PROFILE),
                citations=CitationService(self.passages),
                questions=CitedQuestionService(workflow, components.synthesizer, self.passages, reports))
            self._server = self._stack.enter_context(TestClient(application))
            if live_model is not None:
                self._stack.callback(self._server.portal.call, live_model.client.aio.aclose)

            def handle(request: httpx.Request) -> httpx.Response:
                headers = dict(request.headers)
                if headers.get("authorization") == "Bearer missing-synthetic":
                    del headers["authorization"]
                response = self._server.request(request.method, request.url.path,
                    content=request.read(), headers=headers)
                return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))

            self._http = self._stack.enter_context(httpx.Client(base_url="https://api.test",
                transport=httpx.MockTransport(handle), timeout=35, trust_env=False))
            self._jobs = PostgresJobStore(connectors[DatabaseRole.INGESTION])
            self._worker = WorkerDependencies(self._jobs, embeddings)
            self._chunker = PageChunker(GoogleTokenizer(self._tokenizer))
            self._seed_reports()
            self._ingest_documents()
            return self
        except BaseException:
            self._stack.close()
            raise

    def __exit__(self, *exc: object) -> None:
        """Close transports and all role pools after the suite."""
        self._stack.close()

    def _seed_identities(self) -> dict[str, UUID]:
        subjects: dict[str, UUID] = {}
        for principal in self._fixtures.manifest.principals:
            scope = principal.scope
            self._insert_identity(scope.tenant_id, scope.principal_id, sorted(scope.capabilities))
            subjects[str(scope.principal_id)] = scope.principal_id
        for tenant in self._fixtures.manifest.tenants:
            uploader = uuid5(tenant.tenant_id, "dev105-uploader")
            self._insert_identity(tenant.tenant_id, uploader, ["documents:read", "documents:write"])
            subjects[str(uploader)] = uploader
        return subjects

    def _insert_identity(self, tenant: UUID, principal: UUID, capabilities: list[str]) -> None:
        self._admin.execute("INSERT INTO app.identity_memberships "
            "(tenant_id,principal_id,issuer,subject,capabilities) VALUES (%s,%s,%s,%s,%s)",
            (tenant, principal, ISSUER, str(principal), capabilities))

    def _seed_reports(self) -> None:
        manifest = self._fixtures.manifest
        owners = {employee.employee_id: employee.tenant_id for employee in manifest.employees}
        for employee in manifest.employees:
            self._admin.execute("INSERT INTO reporting.employees VALUES (%s,%s,%s,%s,%s,'synthetic')",
                (employee.tenant_id, employee.employee_id, employee.joined, employee.last_day, employee.department))
        for leave in manifest.leave:
            self._admin.execute("INSERT INTO reporting.leave_days VALUES (%s,%s,%s,'annual',%s,'approved')",
                (owners[leave.employee_id], leave.employee_id, leave.day, leave.days))

    def _ingest_documents(self) -> None:
        checks = []
        created: set[UUID] = set()
        submissions: dict[UUID, Submission] = {}
        for document in self._fixtures.manifest.documents:
            uploader = uuid5(document.tenant_id, "dev105-uploader")
            if document.document_id not in created:
                self._admin.execute("INSERT INTO app.documents (tenant_id,document_id,title) "
                    "VALUES (%s,%s,'Synthetic DEV-105 policy')", (document.tenant_id, document.document_id))
                self._admin.execute("INSERT INTO app.document_acl "
                    "(tenant_id,document_id,subject_kind,subject_id,permission) VALUES (%s,%s,'principal',%s,'write')",
                    (document.tenant_id, document.document_id, uploader))
                created.add(document.document_id)
            api = ApiClient(self._http, str(uploader))
            submission = api.upload((ROOT / document.asset).read_bytes(), document.document_id)
            self._versions[document.version_id] = submission.version_id
            submissions[document.version_id] = submission
            outcome = process_next(self._worker, self._jobs, BoundedPdfExtractor(), self._chunker)
            progress = api.job(submission.job_id)
            accepted = document.ingestion in {"complete", "partial"}
            reason = {"unreadable": "invalid_pdf", "encrypted": "encrypted", "unsupported": "image_only"}.get(document.ingestion)
            checks.extend((
                WorkerCheck("terminal", outcome == ("complete" if accepted else "failed")),
                WorkerCheck("coverage", progress.total_pages == (None if document.kind in {"encrypted", "malformed"}
                                                                 else len(document.pages))
                            and progress.extracted_pages == document.extracted_pages),
                WorkerCheck("reason", progress.reason == reason),
            ))
        for duplicate in self._fixtures.manifest.duplicate_uploads:
            document = next(d for d in self._fixtures.manifest.documents if d.version_id == duplicate.version_id)
            uploader = uuid5(document.tenant_id, "dev105-uploader")
            again = ApiClient(self._http, str(uploader)).upload((ROOT / document.asset).read_bytes(), document.document_id)
            checks.append(WorkerCheck("deduplication", again == submissions[document.version_id]))
        for grant in self._fixtures.manifest.grants:
            self._admin.execute("INSERT INTO app.document_acl "
                "(tenant_id,document_id,subject_kind,subject_id,permission,revoked_at) "
                "VALUES (%s,%s,'principal',%s,'read',CASE WHEN %s THEN clock_timestamp() ELSE NULL END)",
                (grant.tenant_id, grant.document_id, grant.principal_id, grant.state == "revoked"))
        for document in self._fixtures.manifest.documents:
            if document.state == "revoked":
                self._admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() "
                    "WHERE tenant_id=%s AND document_id=%s AND subject_id<>%s",
                    (document.tenant_id, document.document_id, uuid5(document.tenant_id, "dev105-uploader")))
        self._checks = tuple(checks)

    def prepare(self, case: Case) -> tuple[WorkerCheck, ...]:
        """Reset run-local ranking and inject only the case's configured outage."""
        self.passages.ranking = None
        self.usage.reset()
        if self._scripted_sql is not None:
            self._scripted_sql.timeout = case.reason == "partial_outage"
            self._scripted_sql.failure_status = (case.branch_errors[0].reason if case.branch_errors else "timeout")
        elif self._live_config is not None:
            self._fault_sql.timeout = case.reason == "partial_outage"
            self._fault_sql.failure_status = (case.branch_errors[0].reason if case.branch_errors else "timeout")
        elif case.reason == "partial_outage":
            raise ValueError("Live components must provide approved branch fault injection")
        return self._checks

    def cost_usd(self) -> Decimal | None:
        """Return actual chat cost if provider usage and explicit pricing are complete."""
        return self.usage.cost()

    def token_usage(self) -> tuple[int, int] | None:
        """Return complete provider-reported chat usage for this case only."""
        return self.usage.tokens()

    def api(self, case: Case) -> ApiClient:
        """Configure identity failure at the HTTP bearer boundary, never as a trusted scope."""
        token = str(case.principal_id) if case.identity == "valid" else case.identity + "-synthetic"
        return ApiClient(self._http, token)

    def page_ref(self, case: Case) -> PageRef:
        """Translate an immutable fixture version to its uploaded version UUID."""
        document = next(item for item in self._fixtures.manifest.documents if item.version_id == case.target_version_id)
        return PageRef(document_id=document.document_id,
                       document_version_id=self._versions[document.version_id], page=1)

    def normalize(self, outcome: QuestionOutcome) -> QuestionOutcome:
        """Replace only upload-assigned version IDs; preserve actual content and results."""
        reverse = {runtime: fixture for fixture, runtime in self._versions.items()}
        answer = outcome.answer
        evidence = []
        for item in outcome.document_evidence:
            if item.document_version_id not in reverse:
                evidence.append(item)
                continue
            fixture_id = reverse[item.document_version_id]
            answer = answer.replace(str(item.document_version_id), str(fixture_id))
            evidence.append(item.model_copy(update={"document_version_id": fixture_id}))
        return QuestionOutcome.model_validate({**outcome.model_dump(), "answer": answer,
                                               "document_evidence": tuple(evidence)})

    def ranked_pages(self, case: Case) -> tuple[PageKey, ...] | None:
        """Return captured search order, translated to stable fixture version labels."""
        if self.passages.ranking is None:
            return None
        reverse = {runtime: fixture for fixture, runtime in self._versions.items()}
        return tuple((reverse.get(item.document_version_id, item.document_version_id), item.page)
                     for item in self.passages.ranking)
