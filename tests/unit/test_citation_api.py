"""DEV-92 HTTP identity, coordinate, and safe failure regression checks."""

from unittest.mock import Mock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest

from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.citations import CitationService
from hr_intelligence_platform.backend.domain.errors import (
    AuthenticationRequired, InaccessibleObject, PermissionDenied, ProviderUnavailable,
)
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, PageRef
from hr_intelligence_platform.backend.domain.identity import Membership, TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.main import create_app

SCOPE = TrustedScope(tenant_id=UUID(int=1), principal_id=UUID(int=2), capabilities={"documents:read"})
REF = PageRef(document_id=UUID(int=3), document_version_id=UUID(int=4), page=2)
PATH = f"/v1/documents/{REF.document_id}/versions/{REF.document_version_id}/pages/2"


@pytest.fixture
def setup():
    reader, verifier, memberships, audit = (Mock() for _ in range(4))
    evidence = DocumentEvidence(**REF.model_dump(), chunk_id=uuid4(), excerpt="Synthetic page two")
    reader.page.return_value = (evidence,)
    verifier.verify.return_value = VerifiedIdentity(issuer="https://example.test", subject="synthetic")
    memberships.resolve.return_value = Membership(scope=SCOPE, active=True)
    auth = AuthenticationService(verifier, memberships, audit)
    app = create_app(authentication=auth, citations=CitationService(reader))
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer synthetic"
        yield client, reader, verifier, memberships, evidence, app


def test_page_returns_exact_coordinates_chunk_ids_and_no_store(setup):
    client, reader, _, memberships, evidence, app = setup
    for _ in range(2):
        result = client.get(PATH)
        assert result.status_code == 200
        assert result.json() == {**REF.model_dump(mode="json"), "chunks": [evidence.model_dump(mode="json")]}
        assert result.headers["cache-control"] == "no-store"
        assert UUID(result.headers["x-correlation-id"]).version == 4
    assert memberships.resolve.call_count == 2
    assert reader.page.call_count == 2
    reader.page.assert_called_with(SCOPE, REF)
    assert client.get("/health").json() == {"status": "ok"}
    assert app.state.citations is not None


@pytest.mark.parametrize("failure,status", [(InaccessibleObject, 404), (PermissionDenied, 404),
                                           (ProviderUnavailable, 503)])
def test_safe_storage_errors(setup, failure, status, caplog):
    client, reader, *_ = setup
    reader.page.side_effect = failure("private-synthetic-detail")
    response = client.get(PATH)
    assert response.status_code == status
    assert "private-synthetic-detail" not in response.text + caplog.text
    assert response.json()["correlation_id"] == response.headers["x-correlation-id"]


@pytest.mark.parametrize("identity,status", [("missing", 401), ("expired", 401),
                                           ("membership", 403), ("capability", 404)])
def test_identity_is_checked_before_reading(setup, identity, status):
    client, reader, verifier, memberships, *_ = setup
    if identity == "missing":
        del client.headers["Authorization"]
    elif identity == "expired":
        verifier.verify.side_effect = AuthenticationRequired()
    elif identity == "membership":
        memberships.resolve.return_value = Membership(scope=SCOPE, active=False)
    else:
        memberships.resolve.return_value = Membership(
            scope=SCOPE.model_copy(update={"capabilities": frozenset()}), active=True)
    assert client.get(PATH).status_code == status
    reader.page.assert_not_called()


@pytest.mark.parametrize("part,value", [("document", "';DROP TABLE app.documents;--"),
                                      ("version", "private-invalid-id"), ("page", "0"),
                                      ("page", "-1"), ("page", "2147483648"),
                                      ("page", "private-invalid-page")])
def test_invalid_coordinates_never_reach_reader(setup, part, value):
    client, reader, *_ = setup
    parts = {"document": str(REF.document_id), "version": str(REF.document_version_id), "page": "2"}
    parts[part] = value
    response = client.get("/v1/documents/{document}/versions/{version}/pages/{page}".format(**parts))
    assert response.status_code == 422
    assert response.json()["message"] == "Invalid request"
    if "private" in value or "DROP" in value:
        assert value not in response.text
    reader.page.assert_not_called()


def test_path_traversal_is_not_a_file_lookup(setup):
    client, reader, *_ = setup
    assert client.get("/v1/documents/..%2F..%2Fprivate/versions/x/pages/1").status_code == 404
    reader.page.assert_not_called()


@pytest.mark.parametrize("change", ["empty", "document_id", "document_version_id", "page", "budget"])
def test_reader_contract_failures_do_not_return_wrong_evidence(setup, change):
    client, reader, _, _, evidence, _ = setup
    if change == "empty":
        reader.page.return_value = ()
    elif change == "budget":
        reader.page.return_value = (evidence,) * 9
    else:
        reader.page.return_value = (evidence.model_copy(update={change: 1 if change == "page" else uuid4()}),)
    assert client.get(PATH).status_code == (404 if change == "empty" else 503)


def test_missing_service_fails_closed_and_lifespan_cleans_up(setup):
    client, reader, _, _, _, app = setup
    del app.state.citations
    assert client.get(PATH).status_code == 503
    reader.page.assert_not_called()
    # Restore state so the lifespan cleanup can remove it normally.
    app.state.citations = CitationService(reader)
