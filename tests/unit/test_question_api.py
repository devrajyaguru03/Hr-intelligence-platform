"""DEV-101 transport, trusted identity, admission and cancellation regressions."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

from fastapi import Request, Response
from fastapi.testclient import TestClient
import pytest

from hr_intelligence_platform.backend.api.question_limits import QuestionAdmission, QuestionLimits
from hr_intelligence_platform.backend.api.questions import ask_question
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.domain.errors import (
    AuthenticationRequired, PermissionDenied, ProviderUnavailable,
    QuestionDeadlineExceeded, QuestionOverloaded,
)
from hr_intelligence_platform.backend.domain.identity import Membership, TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.domain.questions import QuestionOutcome
from hr_intelligence_platform.backend.main import create_app

SCOPE = TrustedScope(tenant_id=UUID(int=1), principal_id=UUID(int=2), capabilities={"documents:read"})


class Service:
    """Record only synthetic requests and produce a valid clarification."""

    def __init__(self):
        self.calls = []
        self.failure = None

    async def ask(self, scope, command, *, run_id, deadline):
        self.calls.append((scope, command, run_id, deadline))
        if self.failure:
            raise self.failure
        assert 0 < deadline - asyncio.get_running_loop().time() <= 30
        return QuestionOutcome(run_id=run_id, route="clarify", status="clarification",
                               answer="Please specify the period.")


@pytest.fixture
def setup():
    verifier, memberships, audit = Mock(), Mock(), Mock()
    verifier.verify.return_value = VerifiedIdentity(issuer="https://example.test", subject="synthetic")
    memberships.resolve.return_value = Membership(scope=SCOPE, active=True)
    service = Service()
    app = create_app(authentication=AuthenticationService(verifier, memberships, audit), questions=service)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer synthetic"
        yield client, service, verifier, memberships, app
    assert not hasattr(app.state, "questions")
    assert not hasattr(app.state, "question_admission")


def test_response_identity_deadline_fresh_membership_and_health(setup):
    client, service, _, memberships, _ = setup
    for _ in range(2):
        response = client.post("/v1/questions", json={"question": "Synthetic policy?"})
        assert response.status_code == 200
        assert response.json()["status"] == "clarification"
        assert response.json()["run_id"] == response.headers["x-correlation-id"]
        assert response.headers["cache-control"] == "no-store"
        assert service.calls[-1][0] == SCOPE
    assert memberships.resolve.call_count == 2
    assert client.get("/health").json() == {"status": "ok"}
    assert "application/json" in client.get("/openapi.json").json()["paths"]["/v1/questions"]["post"]["requestBody"]["content"]


@pytest.mark.parametrize("payload", [{}, {"question": " "}, {"question": "x\x00"},
    {"question": "x" * 8193}, {"question": "a", "tenant_id": "private"},
    {"question": "a", "mode": "shell"}, {"question": 42}, ["private"],
    {"question": "界" * 3000}])
def test_invalid_inputs_are_safe_and_never_invoke_model(setup, payload, caplog):
    client, service, *_ = setup
    response = client.post("/v1/questions", json=payload)
    assert response.status_code == 422
    assert response.json()["message"] == "Invalid request"
    assert response.json()["correlation_id"] == response.headers["x-correlation-id"]
    assert "private" not in response.text + caplog.text
    assert not service.calls


@pytest.mark.parametrize("body,content_type,status", [(b'{"question":', "application/json", 422),
    (b"x" * 65537, "application/json", 413), (b"question=x", "text/plain", 415),
    (b"[" * 2000, "application/json", 422)])
def test_bounded_body_and_malformed_json(setup, body, content_type, status):
    client, service, *_ = setup
    response = client.post("/v1/questions", content=body, headers={"Content-Type": content_type})
    assert response.status_code == status
    assert not service.calls


@pytest.mark.parametrize("kind,status", [("missing", 401), ("expired", 401), ("revoked", 403)])
def test_authentication_denies_before_execution(setup, kind, status):
    client, service, verifier, memberships, _ = setup
    if kind == "missing":
        del client.headers["Authorization"]
    elif kind == "expired":
        verifier.verify.side_effect = AuthenticationRequired()
    else:
        memberships.resolve.return_value = Membership(scope=SCOPE, active=False)
    assert client.post("/v1/questions", json={"question": "Synthetic?"}).status_code == status
    assert not service.calls


def test_changed_tenant_and_principal_are_resolved_again(setup):
    client, service, _, memberships, _ = setup
    for tenant, principal in ((1, 2), (3, 2), (1, 4)):
        scope = SCOPE.model_copy(update={"tenant_id": UUID(int=tenant), "principal_id": UUID(int=principal)})
        memberships.resolve.return_value = Membership(scope=scope, active=True)
        assert client.post("/v1/questions", json={"question": "Synthetic?"}).status_code == 200
        assert service.calls[-1][0] == scope


@pytest.mark.parametrize("failure,status", [(PermissionDenied, 403), (ProviderUnavailable, 503),
    (TimeoutError, 504), (RuntimeError, 500)])
def test_failures_hide_content_and_disable_caching(setup, failure, status, caplog):
    client, service, *_ = setup
    service.failure = failure("private synthetic token and HR text")
    response = client.post("/v1/questions", json={"question": "private synthetic question"})
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert "private" not in response.text + caplog.text


def test_rate_limit_is_correlated_and_rejections_do_not_call_service(setup):
    client, service, _, _, app = setup
    app.state.question_admission = QuestionAdmission(QuestionLimits(per_minute=1))
    assert client.post("/v1/questions", json={"question": "Synthetic?"}).status_code == 200
    response = client.post("/v1/questions", json={"question": "Synthetic?"})
    assert response.status_code == 429
    assert response.json()["correlation_id"] == response.headers["x-correlation-id"]
    assert response.headers["cache-control"] == "no-store"
    assert len(service.calls) == 1


def test_disabled_endpoint_fails_closed():
    app = create_app()
    from hr_intelligence_platform.backend.api.auth import request_scope
    app.dependency_overrides[request_scope] = lambda: SCOPE
    with TestClient(app) as client:
        assert client.post("/v1/questions", json={"question": "Synthetic?"}).status_code == 503


@pytest.mark.parametrize("field,value", [("per_scope", 0), ("total", 1025),
    ("per_minute", True), ("max_scopes", -1)])
def test_limits_validate_configuration(field, value):
    with pytest.raises(ValueError):
        QuestionLimits(**{field: value})


def test_environment_limits_hide_invalid_values():
    assert QuestionLimits.from_environment({"HR_QUESTION_CONCURRENCY": "3"}).total == 3
    with pytest.raises(ValueError) as error:
        QuestionLimits.from_environment({"HR_QUESTION_CONCURRENCY": "private"})
    assert "private" not in str(error.value)


def test_admission_concurrency_rate_memory_and_scope_isolation():
    now = [0.0]
    admission = QuestionAdmission(QuestionLimits(per_scope=1, total=2, per_minute=2, max_scopes=2), clock=lambda: now[0])
    other = SCOPE.model_copy(update={"tenant_id": UUID(int=3)})
    third = SCOPE.model_copy(update={"principal_id": UUID(int=4)})
    with admission.enter(SCOPE):
        with pytest.raises(QuestionOverloaded), admission.enter(SCOPE):
            pass
        with admission.enter(other):
            with pytest.raises(QuestionOverloaded), admission.enter(third):
                pass
    with admission.enter(SCOPE):
        pass
    with pytest.raises(QuestionOverloaded), admission.enter(SCOPE):
        pass
    with pytest.raises(QuestionOverloaded), admission.enter(third):
        pass
    now[0] = 60
    with admission.enter(third):
        pass
    assert len(admission._scopes) == 1


def test_exception_releases_concurrency_without_resetting_rate():
    admission = QuestionAdmission(QuestionLimits(per_scope=1))
    with pytest.raises(RuntimeError), admission.enter(SCOPE):
        raise RuntimeError()
    with admission.enter(SCOPE):
        pass


@pytest.mark.parametrize("reason", ["disconnect", "cancel", "deadline", "body_disconnect"])
def test_request_cancellation_drains_work_and_holds_admission(reason):
    async def scenario():
        started, cleaning, release, cleaned = (asyncio.Event() for _ in range(4))
        queue = asyncio.Queue()
        await queue.put({"type": "http.disconnect"} if reason == "body_disconnect" else
                        {"type": "http.request", "body": b'{"question":"Synthetic?"}', "more_body": False})
        admission = QuestionAdmission(QuestionLimits(per_scope=1))
        request = Request({"type": "http", "method": "POST", "path": "/v1/questions",
            "headers": [(b"content-type", b"application/json")],
            "app": SimpleNamespace(state=SimpleNamespace(question_admission=admission)),
            "state": {"correlation_id": UUID(int=8),
                "question_deadline": asyncio.get_running_loop().time() + (0.02 if reason == "deadline" else 30)}}, queue.get)

        class BlockingService:
            async def ask(self, scope, command, *, run_id, deadline):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaning.set()
                    await release.wait()
                    cleaned.set()

        task = asyncio.create_task(ask_question(request, Response(), SCOPE, BlockingService()))
        if reason == "body_disconnect":
            assert (await task).status_code == 499
            assert not started.is_set()
            return
        await started.wait()
        if reason == "disconnect":
            await queue.put({"type": "http.disconnect"})
        elif reason == "cancel":
            task.cancel()
        await asyncio.wait_for(cleaning.wait(), 1)
        assert not task.done()
        with pytest.raises(QuestionOverloaded), admission.enter(SCOPE):
            pass
        # Repeated cancellation must not abandon the thread/model cleanup owner.
        if reason == "cancel":
            task.cancel()
        release.set()
        if reason == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        elif reason == "deadline":
            with pytest.raises(QuestionDeadlineExceeded):
                await task
        else:
            assert (await task).status_code == 499
        assert cleaned.is_set()
        with admission.enter(SCOPE):
            pass
    asyncio.run(scenario())


def test_expired_request_never_starts_service():
    async def scenario():
        request = Request({"type": "http", "headers": [],
            "app": SimpleNamespace(state=SimpleNamespace(question_admission=QuestionAdmission(QuestionLimits()))),
            "state": {"question_deadline": asyncio.get_running_loop().time() - 1}})
        service = Service()
        with pytest.raises(QuestionDeadlineExceeded):
            await ask_question(request, Response(), SCOPE, service)
        assert not service.calls
    asyncio.run(scenario())


@pytest.mark.parametrize("route", ["document", "sql", "both", "clarify"])
def test_http_runs_existing_graph_synthesis_and_evidence_verifier(route):
    from hr_intelligence_platform.backend.api.auth import request_scope
    from tests.unit.test_cited_answers import setup as build_service
    from tests.unit.test_questions import SCOPE as BOTH_SCOPE
    service, *_ = build_service(route)
    app = create_app(questions=service)
    app.dependency_overrides[request_scope] = lambda: BOTH_SCOPE
    with TestClient(app) as client:
        result = client.post("/v1/questions", json={"question": "Synthetic January 2026 question"})
    assert result.status_code == 200
    body = result.json()
    assert body["status"] == ("clarification" if route == "clarify" else "complete")
    assert bool(body["document_evidence"]) == (route in {"document", "both"})
    assert bool(body["report_evidence"]) == (route in {"sql", "both"})
    assert body["run_id"] == result.headers["x-correlation-id"]


@pytest.mark.parametrize("route", ["document", "sql", "both"])
def test_real_service_denies_missing_source_permissions_at_http_boundary(route):
    from hr_intelligence_platform.backend.api.auth import request_scope
    from tests.unit.test_cited_answers import setup as build_service
    service, synth, *_ = build_service(route)
    app = create_app(questions=service)
    app.dependency_overrides[request_scope] = lambda: SCOPE.model_copy(update={"capabilities": frozenset()})
    with TestClient(app) as client:
        response = client.post("/v1/questions", json={"question": "Synthetic January 2026 question", "mode": route})
    assert response.status_code == 403
    assert not synth.calls


@pytest.mark.parametrize("failure", [False, True])
def test_runtime_composes_async_service_and_closes_it_before_pools(monkeypatch, failure):
    from contextlib import contextmanager
    from hr_intelligence_platform.backend import main
    from hr_intelligence_platform.backend.adapters.model_config import ModelConfig
    events = []
    connectors = []

    @contextmanager
    def connector(role):
        value = Mock(role=role)
        connectors.append(value)
        events.append("pool-open")
        try:
            yield value
        finally:
            events.append("pool-close")

    @contextmanager
    def models(*args, **kwargs):
        yield SimpleNamespace(embedder=Mock(), model=Mock())

    @asynccontextmanager
    async def question_factory(*args, **kwargs):
        assert len(connectors) == 3
        events.append("questions-open")
        try:
            if failure:
                raise RuntimeError("synthetic startup failure")
            yield Service()
        finally:
            events.append("questions-close")

    monkeypatch.setenv("HR_QUESTIONS_ENABLED", "1")
    monkeypatch.setenv("HR_DOCUMENTS_ENABLED", "0")
    monkeypatch.setattr(main, "oidc_config_from_environment", lambda env: None)
    monkeypatch.setattr(main, "model_config_from_environment", lambda *args, **kwargs: ModelConfig())
    monkeypatch.setattr(main, "open_connector", connector)
    monkeypatch.setattr(main, "open_model_resources", models)
    monkeypatch.setattr(main, "open_question_service", question_factory)
    app = create_app()
    from hr_intelligence_platform.backend.api.auth import request_scope
    app.dependency_overrides[request_scope] = lambda: SCOPE
    if failure:
        with pytest.raises(RuntimeError, match="synthetic startup failure"), TestClient(app):
            pass
    else:
        with TestClient(app) as client:
            assert client.post("/v1/questions", json={"question": "Synthetic?"}).status_code == 200
    assert events == ["pool-open"] * 3 + ["questions-open", "questions-close"] + ["pool-close"] * 3
    for name in ("questions", "question_setup", "question_admission", "dependencies"):
        assert not hasattr(app.state, name)


@pytest.mark.parametrize("setting,value", [("HR_QUESTIONS_ENABLED", "invalid"),
    ("HR_QUESTIONS_ENABLED", "1"), ("HR_QUESTION_CONCURRENCY", "0")])
def test_bad_question_configuration_fails_before_pools(monkeypatch, setting, value):
    from hr_intelligence_platform.backend import main
    monkeypatch.setenv("HR_MODELS_ENABLED", "0")
    monkeypatch.setenv(setting, value)
    opened = Mock()
    monkeypatch.setattr(main, "open_connector", opened)
    with pytest.raises(ValueError), TestClient(create_app()):
        pass
    opened.assert_not_called()


def test_real_asgi_disconnect_cancels_and_drains_request_work():
    async def scenario():
        from hr_intelligence_platform.backend.api.auth import request_scope
        started, cancelled = asyncio.Event(), asyncio.Event()
        queue = asyncio.Queue()
        await queue.put({"type": "http.request", "body": b'{"question":"Synthetic?"}', "more_body": False})

        class BlockingService:
            async def ask(self, *args, **kwargs):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

        app = create_app(questions=BlockingService())
        app.dependency_overrides[request_scope] = lambda: SCOPE
        messages = []

        async def send(message):
            messages.append(message)

        async with app.router.lifespan_context(app):
            task = asyncio.create_task(app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1", "scheme": "http", "method": "POST", "root_path": "",
                "path": "/v1/questions", "raw_path": b"/v1/questions", "query_string": b"",
                "headers": [(b"content-type", b"application/json")], "client": ("127.0.0.1", 1000),
                "server": ("test", 80)}, queue.get, send))
            await asyncio.wait_for(started.wait(), 1)
            await queue.put({"type": "http.disconnect"})
            await asyncio.wait_for(task, 1)
            assert cancelled.is_set()
            assert app.state.question_admission._active == 0
            assert not any(b"Synthetic?" in message.get("body", b"") for message in messages)
    asyncio.run(scenario())


def test_non_utf8_json_is_a_stable_validation_error(setup):
    client, service, *_ = setup
    response = client.post("/v1/questions", content=b'{"question":"\xff"}',
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json()["message"] == "Invalid request"
    assert not service.calls


def test_error_contracts_are_in_openapi(setup):
    client, *_ = setup
    schema = client.get("/openapi.json").json()
    responses = schema["paths"]["/v1/questions"]["post"]["responses"]
    for status in (401, 403, 413, 415, 422, 429, 503, 504):
        assert responses[str(status)]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ErrorResponse"}


def test_streaming_body_is_bounded_without_content_length(setup):
    client, service, *_ = setup
    def body():
        yield b'{"question":"'
        yield b"x" * 32768
        yield b"x" * 32768
        yield b'"}'
    response = client.post("/v1/questions", content=body(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert not service.calls
