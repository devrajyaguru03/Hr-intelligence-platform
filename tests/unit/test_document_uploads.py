"""Synthetic HTTP/streaming and application security checks for DEV-86."""

import asyncio
from unittest.mock import Mock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
from starlette.requests import Request

from hr_intelligence_platform.backend.api.uploads import read_upload
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.ingest import DocumentService
from hr_intelligence_platform.backend.domain.errors import (
    AuthenticationRequired, InaccessibleObject, ProviderUnavailable, UnsupportedUpload, UploadTooLarge,
)
from hr_intelligence_platform.backend.domain.identity import Membership, TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile, JobStatus, Submission
from hr_intelligence_platform.backend.main import create_app

PROFILE = IndexingProfile(model="synthetic", dimensions=3, chunker_version="v1")
SCOPE = TrustedScope(tenant_id=UUID(int=1), principal_id=UUID(int=2),
                     capabilities=frozenset({"documents:read", "documents:write"}))
PDF = b"%PDF-synthetic-only"


def authentication(scope=SCOPE):
    """Use actual authentication orchestration with deterministic verifier/membership ports."""
    verifier, membership, audit = Mock(), Mock(), Mock()
    verifier.verify.return_value = VerifiedIdentity(issuer="https://example.test", subject="synthetic")
    membership.resolve.return_value = Membership(scope=scope, active=True)
    return AuthenticationService(verifier, membership, audit), verifier, membership


@pytest.fixture
def setup():
    store, audit = Mock(), Mock()
    submission = Submission(document_id=uuid4(), version_id=uuid4(), job_id=uuid4())
    store.submit.return_value = submission
    store.status.return_value = JobStatus(**submission.model_dump(), state="queued")
    service = DocumentService(store, store, store, audit, PROFILE, max_bytes=128)
    auth, verifier, membership = authentication()
    with TestClient(create_app(authentication=auth, documents=service)) as client:
        client.headers["Authorization"] = "Bearer synthetic"
        yield client, store, audit, service, verifier, membership


def test_http_upload_status_delete_and_server_scope(setup):
    client, store, _, _, _, _ = setup
    response = client.post("/v1/documents", files={"file": ("../../private.pdf", PDF, "text/plain")})
    assert response.status_code == 202
    ids = response.json()
    assert set(ids) == {"document_id", "version_id", "job_id"}
    assert store.submit.call_args.args == (SCOPE, None, PDF, PROFILE)
    assert str(store.submit.call_args.kwargs["correlation_id"]) == response.headers["x-correlation-id"]
    revision = client.post("/v1/documents", files={"file": ("x.pdf", PDF)},
                           data={"document_id": ids["document_id"]})
    assert revision.status_code == 202
    assert store.submit.call_args.args[1] == UUID(ids["document_id"])
    assert client.get("/v1/jobs/" + ids["job_id"]).json()["state"] == "queued"
    assert client.delete("/v1/documents/" + ids["document_id"]).status_code == 204
    assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("pdf,status", [(b"plain text private-content", 415), (b"%PDF", 415),
                                        (b"%PDF-" + b"x" * 124, 413), (b"", 415)])
def test_invalid_uploads_never_reach_storage_or_leak_content(setup, pdf, status, caplog):
    client, store, audit, *_ = setup
    response = client.post("/v1/documents", files={"file": ("private-name", pdf)})
    assert response.status_code == status
    store.submit.assert_not_called()
    audit.append.assert_called_once()
    assert "private" not in response.text + caplog.text
    assert response.json()["correlation_id"] == response.headers["x-correlation-id"]


@pytest.mark.parametrize("data", [{"tenant_id": "malicious"}, {"principal_id": "malicious"},
                                  {"document_id": "'; DROP TABLE app.documents;--"}])
def test_multipart_identity_and_malicious_id_are_rejected(setup, data):
    client, store, *_ = setup
    assert client.post("/v1/documents", files={"file": ("x", PDF)}, data=data).status_code == 415
    store.submit.assert_not_called()


@pytest.mark.parametrize("path,method", [("/v1/documents", "post"),
                                        ("/v1/jobs/" + str(UUID(int=5)), "get"),
                                        ("/v1/documents/" + str(UUID(int=5)), "delete")])
def test_missing_expired_or_revoked_identity_never_reaches_storage(setup, path, method):
    client, store, _, _, verifier, membership = setup
    request = getattr(client, method)
    del client.headers["Authorization"]
    assert request(path).status_code == 401
    client.headers["Authorization"] = "Bearer expired"
    verifier.verify.side_effect = AuthenticationRequired()
    assert request(path).status_code == 401
    verifier.verify.side_effect = None
    membership.resolve.return_value = Membership(scope=SCOPE, active=False)
    assert request(path).status_code == 403
    store.submit.assert_not_called()
    store.status.assert_not_called()
    store.delete.assert_not_called()


@pytest.mark.parametrize("error,status", [(InaccessibleObject, 404), (ProviderUnavailable, 503)])
def test_safe_storage_failures_are_audited(setup, error, status):
    client, store, audit, *_ = setup
    for operation in (store.submit, store.status, store.delete):
        operation.side_effect = error("private synthetic detail")
    responses = [client.post("/v1/documents", files={"file": ("x", PDF)}),
                 client.get("/v1/jobs/" + str(uuid4())), client.delete("/v1/documents/" + str(uuid4()))]
    assert [r.status_code for r in responses] == [status] * 3
    assert audit.append.call_count == 3
    assert all("private" not in r.text for r in responses)


def test_missing_capabilities_and_unconfigured_storage_fail_closed():
    scope = SCOPE.model_copy(update={"capabilities": frozenset()})
    auth, *_ = authentication(scope)
    with TestClient(create_app(authentication=auth)) as client:
        response = client.post("/v1/documents", headers={"Authorization": "Bearer synthetic"})
        assert response.status_code == 404
    auth, *_ = authentication()
    with TestClient(create_app(authentication=auth)) as client:
        assert client.post("/v1/documents", headers={"Authorization": "Bearer synthetic"}).status_code == 503


def multipart_request(body, *, length=None, pieces=1):
    """Expose an ASGI body in controlled chunks, optionally without Content-Length."""
    headers = [(b"content-type", b"multipart/form-data; boundary=test")]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    chunks = iter([body[i:i+pieces] for i in range(0, len(body), pieces)] + [b""])
    async def receive():
        chunk = next(chunks)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunk)}
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers}, receive)


def body(pdf=PDF):
    return b'--test\r\nContent-Disposition: form-data; name="file"; filename="x"\r\n\r\n' + pdf + b'\r\n--test--\r\n'


def test_streamed_limits_apply_without_content_length_and_across_chunk_boundaries():
    assert asyncio.run(read_upload(multipart_request(body(), pieces=1), 128)) == (PDF, None)
    with pytest.raises(UploadTooLarge):
        asyncio.run(read_upload(multipart_request(body(b"%PDF-" + b"x" * 124), pieces=7), 128))
    with pytest.raises(UploadTooLarge):
        asyncio.run(read_upload(multipart_request(b"x" * 70000, length=70000), 128))


@pytest.mark.parametrize("payload", [body()[:-12], body().replace(b'--test--', b'--test\r\n'),
                                      body().replace(b'name="file"', b'name="unknown"'),
                                      body() + b"x" * 70000])
def test_truncated_unknown_and_unbounded_multipart_are_rejected(payload):
    with pytest.raises((UnsupportedUpload, UploadTooLarge)):
        asyncio.run(read_upload(multipart_request(payload, pieces=1024), 128))


def test_service_rechecks_limits_and_access_without_http(setup):
    _, store, audit, service, *_ = setup
    for content, error in [(b"bad", UnsupportedUpload), (b"%PDF-" + b"x" * 128, UploadTooLarge)]:
        with pytest.raises(error):
            service.submit(SCOPE, None, content, uuid4())
    scope = SCOPE.model_copy(update={"capabilities": frozenset()})
    for call in (lambda: service.submit(scope, None, PDF, uuid4()),
                 lambda: service.status(scope, uuid4(), uuid4()),
                 lambda: service.delete(scope, uuid4(), uuid4())):
        with pytest.raises(InaccessibleObject):
            call()
    assert audit.append.call_count == 5
    store.submit.assert_not_called()


@pytest.mark.parametrize("limit", [0, True, 10485761])
def test_invalid_upload_limits_fail_at_composition(limit):
    with pytest.raises(ValueError):
        DocumentService(Mock(), Mock(), Mock(), Mock(), PROFILE, max_bytes=limit)


def test_exact_byte_limit_is_accepted(setup):
    client, store, *_ = setup
    pdf = b"%PDF-" + b"x" * 123
    assert client.post("/v1/documents", files={"file": ("x", pdf)}).status_code == 202
    assert store.submit.call_args.args[2] == pdf


@pytest.mark.parametrize("payload", [
    b'--test\r\nContent-Disposition: form-data; name="document_id"\r\n\r\n' + b'x' * 37 + b'\r\n--test--\r\n',
    body().replace(b'--test--\r\n', body()),
    b'--test\r\nContent-Disposition: form-data; name="file"\r\nX-Test: ' + b'x' * 5000 + b'\r\n\r\n%PDF-x\r\n--test--\r\n',
])
def test_field_header_and_duplicate_part_limits(payload):
    with pytest.raises(UnsupportedUpload):
        asyncio.run(read_upload(multipart_request(payload, pieces=16), 128))


def test_huge_content_length_is_safe():
    request = multipart_request(body(), length="9" * 5000)
    with pytest.raises(UploadTooLarge):
        asyncio.run(read_upload(request, 128))


def test_documents_only_startup_opens_one_application_pool(monkeypatch):
    from hr_intelligence_platform.backend.adapters import resources
    from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
    connector = Mock(role=DatabaseRole.APPLICATION)
    constructor = Mock(return_value=connector)
    monkeypatch.setattr(resources, "PostgresConnector", constructor)
    monkeypatch.setenv("HR_DOCUMENTS_ENABLED", "1")
    monkeypatch.setenv("HR_MODELS_ENABLED", "0")
    monkeypatch.delenv("HR_OIDC_ISSUER", raising=False)
    app = create_app()
    with TestClient(app) as client:
        assert isinstance(app.state.documents, DocumentService)
        assert client.get("/health").status_code == 200
        constructor.assert_called_once_with(DatabaseRole.APPLICATION)
    connector.pool.close.assert_called_once()
    assert not hasattr(app.state, "documents")
