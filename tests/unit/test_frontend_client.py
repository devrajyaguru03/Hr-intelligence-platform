"""DEV-102 typed transport, safe errors and outbound credential boundaries."""

from uuid import UUID

import httpx
import pytest

from hr_intelligence_platform.backend.domain.evidence import PageRef
from hr_intelligence_platform.backend.domain.questions import QuestionCommand
from hr_intelligence_platform.frontend.api_client import (
    ApiClient, ClientError, MAX_PDF_BYTES, MAX_RESPONSE_BYTES, connect, validate_base_url,
)
from hr_intelligence_platform.frontend.login_client import FrontendSettings, lookup_session

IDS = {"document_id": str(UUID(int=1)), "version_id": str(UUID(int=2)), "job_id": str(UUID(int=3))}


def test_typed_questions_uploads_and_progress():
    calls = []

    def handle(request):
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer synthetic"
        if request.url.path == "/v1/questions":
            return httpx.Response(200, json={"run_id": str(UUID(int=4)), "route": "clarify",
                "status": "clarification", "answer": "Specify a period."})
        if request.method == "POST":
            assert b'filename="document.pdf"' in request.content
            return httpx.Response(202, json=IDS)
        return httpx.Response(200, json={**IDS, "state": "running"})

    with httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(handle)) as http:
        api = ApiClient(http, "synthetic")
        assert api.ask(QuestionCommand(question="Synthetic?")).status == "clarification"
        assert api.upload(b"%PDF-1.7 synthetic").job_id == UUID(int=3)
        assert api.job(UUID(int=3)).state == "running"
    assert len(calls) == 3


@pytest.mark.parametrize("status", [401, 403, 404, 413, 415, 422, 429, 500, 503, 504, 302])
def test_errors_never_reflect_server_data(status, caplog):
    with httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(
            lambda _: httpx.Response(status, text="private HR secret-token",
                headers={"X-Correlation-ID": str(UUID(int=7)), "Location": "https://attacker.test"}))) as http:
        with pytest.raises(ClientError) as caught:
            ApiClient(http, "secret-token").job(UUID(int=3))
        assert caught.value.correlation_id == UUID(int=7)
        assert "private" not in str(caught.value) + caplog.text
        assert "secret-token" not in str(caught.value) + caplog.text


@pytest.mark.parametrize("url", ["http://remote.test", "https://user:password@api.test",
    "https://api.test/path", "https://api.test/?token=private", "file:///tmp/x", "https://api.test/#x"])
def test_unsafe_origins_rejected_without_reflecting_values(url):
    with pytest.raises(ValueError) as caught:
        validate_base_url(url)
    assert url not in str(caught.value)


def test_local_development_and_verified_transport():
    assert validate_base_url("http://127.0.0.1:8000") == "http://127.0.0.1:8000"
    with connect("https://api.test", "synthetic") as api:
        assert api._client.follow_redirects is False
        assert api._client.trust_env is False
        assert api._client.timeout.read == 35


@pytest.mark.parametrize("payload,status", [(b"fake.pdf", 415), (b"%PDF-" + b"x" * MAX_PDF_BYTES, 413)])
def test_invalid_upload_never_sends_request(payload, status):
    def forbidden(_):
        pytest.fail("Invalid PDF reached transport")
    with httpx.Client(transport=httpx.MockTransport(forbidden)) as http:
        with pytest.raises(ClientError) as caught:
            ApiClient(http, "synthetic").upload(payload)
        assert caught.value.status == status


@pytest.mark.parametrize("response", [httpx.Response(200, text="private invalid JSON"),
    httpx.Response(200, json={**IDS, "state": "made-up"}),
    httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1)),
    httpx.Response(200, json={**IDS, "job_id": str(UUID(int=9)), "state": "running"})])
def test_malformed_oversized_and_mismatched_results_fail_closed(response):
    with httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(lambda _: response)) as http:
        with pytest.raises(ClientError, match="service is unavailable"):
            ApiClient(http, "synthetic").job(UUID(int=3))


def test_citation_coordinates_are_checked():
    ref = PageRef(document_id=UUID(int=1), document_version_id=UUID(int=2), page=1)
    payload = {**ref.model_dump(mode="json"), "chunks": [{**ref.model_dump(mode="json"),
        "page": 2, "chunk_id": str(UUID(int=6)), "excerpt": "Synthetic"}]}
    with httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=payload))) as http:
        with pytest.raises(ClientError):
            ApiClient(http, "synthetic").page(ref)


@pytest.mark.parametrize("token", ["", "bad\r\nheader", "bad token", "x" * 16385])
def test_invalid_tokens_are_rejected(token):
    with httpx.Client() as http:
        with pytest.raises(ClientError) as caught:
            ApiClient(http, token)
        assert caught.value.status == 401


def test_private_session_lookup_and_logout():
    settings = FrontendSettings("https://api.test", "https://app.test", "s" * 32)
    def handle(request):
        assert request.headers["Authorization"] == "Bearer " + "s" * 32
        assert "synthetic-access" not in request.content.decode()
        return httpx.Response(200, json={"token": "synthetic-access"})
    transport = httpx.MockTransport(handle)
    result = lookup_session(settings, "h" * 43, transport=transport)
    assert result.token == "synthetic-access"
    assert "synthetic-access" not in repr(result)
    assert lookup_session(settings, "h" * 43, logout=True, transport=transport) is None


def test_network_failure_is_safe_and_not_retried():
    calls = []
    def handle(request):
        calls.append(request)
        raise httpx.ConnectError("private provider error")
    with httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(ClientError) as caught:
            ApiClient(http, "synthetic").upload(b"%PDF-1.7")
    assert len(calls) == 1
    assert "private" not in str(caught.value)
