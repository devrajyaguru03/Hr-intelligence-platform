"""Run the frontend HTTP client against the real FastAPI boundary and auth service."""

from unittest.mock import Mock
from uuid import UUID

from fastapi.testclient import TestClient
import httpx
import pytest

from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.citations import CitationService
from hr_intelligence_platform.backend.application.ingest import DocumentService
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, PageRef
from hr_intelligence_platform.backend.domain.errors import InaccessibleObject
from hr_intelligence_platform.backend.domain.identity import Membership, TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile, JobStatus, Submission
from hr_intelligence_platform.backend.domain.questions import QuestionCommand, QuestionOutcome
from hr_intelligence_platform.backend.main import create_app
from hr_intelligence_platform.frontend.api_client import ApiClient, ClientError


def test_client_wire_contract_identity_changes_and_revoked_citation():
    scope = TrustedScope(tenant_id=UUID(int=1), principal_id=UUID(int=2),
                         capabilities={"documents:read", "documents:write"})
    other = TrustedScope(tenant_id=UUID(int=11), principal_id=UUID(int=12),
                         capabilities={"documents:read", "documents:write"})
    verifier, memberships, audit, store, reader = (Mock() for _ in range(5))
    verifier.verify.return_value = VerifiedIdentity(issuer="https://id.test", subject="synthetic")
    memberships.resolve.return_value = Membership(scope=scope, active=True)
    submission = Submission(document_id=UUID(int=3), version_id=UUID(int=4), job_id=UUID(int=5))
    store.submit.return_value = submission
    store.status.return_value = JobStatus(**submission.model_dump(), state="queued")
    ref = PageRef(document_id=submission.document_id, document_version_id=submission.version_id, page=1)
    evidence = DocumentEvidence(**ref.model_dump(), chunk_id=UUID(int=6), excerpt="Synthetic policy")
    reader.page.return_value = (evidence,)

    class Questions:
        async def ask(self, verified, command, *, run_id, deadline):
            assert verified == scope
            return QuestionOutcome(run_id=run_id, route="clarify", status="clarification", answer="Specify dates.")

    app = create_app(authentication=AuthenticationService(verifier, memberships, audit),
        documents=DocumentService(store, store, store, audit,
            IndexingProfile(model="synthetic", dimensions=3, chunker_version="v1")),
        citations=CitationService(reader), questions=Questions())
    with TestClient(app) as server:
        def handle(request):
            response = server.request(request.method, request.url.path,
                content=request.read(), headers=dict(request.headers))
            return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))

        with httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(handle)) as http:
            api = ApiClient(http, "synthetic")
            assert api.ask(QuestionCommand(question="Synthetic policy?")).status == "clarification"
            assert api.upload(b"%PDF-synthetic") == submission
            assert store.submit.call_args.args[0] == scope
            assert api.job(submission.job_id).state == "queued"
            assert api.page(ref).chunks == (evidence,)
            reader.page.side_effect = InaccessibleObject()
            with pytest.raises(ClientError) as revoked:
                api.page(ref)
            assert revoked.value.status == 404
            memberships.resolve.return_value = Membership(scope=other, active=True)
            with pytest.raises(ClientError):
                api.page(ref)
            assert reader.page.call_args.args[0] == other
            memberships.resolve.return_value = Membership(scope=scope, active=False)
            with pytest.raises(ClientError) as denied:
                api.job(submission.job_id)
            assert denied.value.status == 403
        assert server.get("/health").json() == {"status": "ok"}
