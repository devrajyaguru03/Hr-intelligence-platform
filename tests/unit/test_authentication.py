"""DEV-83 deterministic security coverage with synthetic tokens and no network."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from typing import Annotated
from unittest.mock import MagicMock, Mock
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends
from fastapi.testclient import TestClient
import httpx
import jwt
import psycopg
import pytest

from hr_intelligence_platform.backend.adapters.oidc import (
    IdentityConfigurationError, MAX_JWKS_BYTES, OidcConfig, OidcVerifier,
    oidc_config_from_environment,
)
from hr_intelligence_platform.backend.adapters.identity import (
    PostgresIdentityStore, validate_identity_database_transport,
)
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.api.auth import request_scope, require_capability
from hr_intelligence_platform.backend.domain.errors import (
    AuthenticationRequired, InaccessibleObject, PermissionDenied, ProviderUnavailable,
)
from hr_intelligence_platform.backend.domain.identity import (
    Membership, SecurityEvent, TrustedScope, VerifiedIdentity,
)
from hr_intelligence_platform.backend.main import create_app

ISSUER = "https://identity.example.test/"
AUDIENCE = "synthetic-hr-api"
JWKS = ISSUER + "keys"
NOW = 1900000000
SCOPE = TrustedScope(tenant_id=UUID(int=1), principal_id=UUID(int=2),
                     capabilities=frozenset({"documents:read"}))


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    """Control claim-validation time and isolate configuration from the host."""
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(NOW, tz=tz or timezone.utc)
    monkeypatch.setattr(jwt.api_jwt, "datetime", FixedDatetime)
    for name in ("HR_OIDC_ISSUER", "HR_OIDC_AUDIENCE", "HR_OIDC_JWKS_URL", "HR_MODELS_ENABLED"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def signing_keys():
    """Generate ephemeral synthetic signing material; never use provider credentials."""
    return [rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)]


def token(key, *, kid="one", changes=None, remove=(), headers=None):
    """Sign a synthetic access token with controlled claims."""
    claims = {"iss": ISSUER, "sub": "synthetic-user", "aud": AUDIENCE,
              "iat": NOW - 30, "exp": NOW + 300}
    claims.update(changes or {})
    for name in remove:
        claims.pop(name)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid, **(headers or {})})


def jwk(key, kid="one"):
    """Export only a public verification key to the synthetic provider response."""
    return {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())),
            "kid": kid, "alg": "RS256", "use": "sig"}


def verifier_for(handler, clock=None):
    """Build a verifier backed exclusively by an in-memory HTTP transport."""
    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    verifier = OidcVerifier(OidcConfig(ISSUER, AUDIENCE, JWKS), client,
                            **({"clock": clock} if clock else {}))
    return verifier, client


@pytest.mark.parametrize("changes,remove", [
    ({"exp": NOW}, ()), ({"iss": "https://attacker.invalid"}, ()),
    ({"aud": "another-api"}, ()), ({"aud": [AUDIENCE, "another-api"]}, ()),
    ({"iat": NOW + 1}, ()), ({"nbf": NOW + 1}, ()), ({"sub": ""}, ()),
    ({"sub": 1}, ()), ({"sub": "x" * 256}, ()), ({"exp": str(NOW + 10)}, ()),
    ({"iat": True}, ()), ({"nbf": str(NOW - 10)}, ()),
    ({"exp": float("inf")}, ()),
    ({}, ("exp",)), ({}, ("iat",)), ({}, ("iss",)), ({}, ("aud",)), ({}, ("sub",)),
])
def test_invalid_claims_fail_closed(signing_keys, changes, remove):
    verifier, client = verifier_for(lambda _: httpx.Response(200, json={"keys": [jwk(signing_keys[0])]}))
    with client, pytest.raises(AuthenticationRequired):
        verifier.verify(token(signing_keys[0], changes=changes, remove=remove))


def test_forgery_algorithm_confusion_and_token_urls_are_rejected(signing_keys):
    handler = Mock(return_value=httpx.Response(200, json={"keys": [jwk(signing_keys[0])]}))
    verifier, client = verifier_for(handler)
    forged = token(signing_keys[1])
    unsigned = jwt.encode({"sub": "attacker"}, "", algorithm="none", headers={"kid": "one"})
    symmetric = jwt.encode({"sub": "attacker"}, "x" * 32, algorithm="HS256", headers={"kid": "one"})
    with client:
        for value in (forged, unsigned, symmetric, "bad", "x" * 16385, "é",
                      token(signing_keys[0], headers={"jku": "https://attacker.invalid"}),
                      token(signing_keys[0], headers={"crit": ["unrecognized"]})):
            with pytest.raises(AuthenticationRequired):
                verifier.verify(value)
    assert handler.call_count == 1
    assert str(handler.call_args.args[0].url) == JWKS


def test_refresh_rotation_cache_expiry_and_unknown_kid_budget(signing_keys):
    clock = [100.0]
    keys = [jwk(signing_keys[0])]
    handler = Mock(side_effect=lambda _: httpx.Response(200, json={"keys": list(keys)}))
    verifier, client = verifier_for(handler, lambda: clock[0])
    with client:
        first = verifier.verify(token(signing_keys[0]))
        assert first == VerifiedIdentity(issuer=ISSUER, subject="synthetic-user")
        assert verifier.verify(token(signing_keys[0], changes={"exp": NOW + 600})) == first
        assert handler.call_count == 1
        keys[:] = [jwk(signing_keys[1], "two")]
        with pytest.raises(AuthenticationRequired):
            verifier.verify(token(signing_keys[1], kid="two"))
        clock[0] += 31
        assert verifier.verify(token(signing_keys[1], kid="two")) == first
        assert handler.call_count == 2
        for index in range(20):
            with pytest.raises(AuthenticationRequired):
                verifier.verify(token(signing_keys[0], kid=str(index)))
        assert handler.call_count == 2
        with pytest.raises(AuthenticationRequired):
            verifier.verify(token(signing_keys[0]))
        clock[0] += 301
        handler.side_effect = httpx.ConnectError("synthetic-private-detail")
        with pytest.raises(ProviderUnavailable) as failure:
            verifier.verify(token(signing_keys[1], kid="two"))
        assert "synthetic-private-detail" not in str(failure.value)
        with pytest.raises(ProviderUnavailable):
            verifier.verify(token(signing_keys[1], kid="two"))
        assert handler.call_count == 3


@pytest.mark.parametrize("status,body", [
    (302, b""), (503, b"private"), (200, b"not json"), (200, b"[]"),
    (200, b'{"keys": []}'), (200, b'{"keys": [null]}'),
    (200, b"x" * (MAX_JWKS_BYTES + 1)),
    (200, json.dumps({"keys": [{}] * 33}).encode()),
])
def test_bad_jwks_is_safe_and_never_redirects(signing_keys, status, body):
    handler = Mock(return_value=httpx.Response(status, content=body,
                                              headers={"location": "https://attacker.invalid"}))
    verifier, client = verifier_for(handler)
    with client, pytest.raises(ProviderUnavailable):
        verifier.verify(token(signing_keys[0]))
    assert handler.call_count == 1


@pytest.mark.parametrize("change", [
    {"kid": ""}, {"key_ops": ["sign"]}, {"d": "private"},
    {"n": "invalid"}, {"use": "enc"}, {"alg": "HS256"},
])
def test_unsafe_key_metadata_is_rejected(signing_keys, change):
    verifier, client = verifier_for(lambda _: httpx.Response(
        200, json={"keys": [{**jwk(signing_keys[0]), **change}]}))
    with client, pytest.raises(ProviderUnavailable):
        verifier.verify(token(signing_keys[0]))


@pytest.mark.parametrize("url", ["http://identity.test", "https://user:password@identity.test",
                                 "https://identity.test/#fragment", "https://identity.test:bad",
                                 "https://identity.test:8443", "https://identity.test/\n"])
def test_unsafe_configuration_is_redacted(url):
    with pytest.raises(IdentityConfigurationError) as failure:
        OidcConfig(url, AUDIENCE, JWKS)
    assert url not in str(failure.value)


def test_configuration_requires_complete_setup():
    assert oidc_config_from_environment({}) is None
    with pytest.raises(IdentityConfigurationError):
        oidc_config_from_environment({"HR_OIDC_ISSUER": ISSUER})
    assert oidc_config_from_environment({"HR_OIDC_ISSUER": ISSUER,
        "HR_OIDC_AUDIENCE": AUDIENCE, "HR_OIDC_JWKS_URL": JWKS}) == OidcConfig(ISSUER, AUDIENCE, JWKS)


@dataclass
class IdentityFake:
    """Port fake for controlled membership changes and append-only event capture."""
    membership: Membership | None = field(default_factory=lambda: Membership(scope=SCOPE, active=True))
    events: list[SecurityEvent] = field(default_factory=list)
    calls: int = 0

    def resolve(self, identity):
        self.calls += 1
        return self.membership

    def append(self, event):
        self.events.append(event)


def service_for(fake):
    verified = Mock()
    verified.verify.return_value = VerifiedIdentity(issuer=ISSUER, subject="synthetic-user")
    return AuthenticationService(verified, fake, fake), verified


def test_membership_revocation_is_checked_on_every_request():
    store = IdentityFake()
    service, _ = service_for(store)
    assert service.authenticate("synthetic-token", UUID(int=3)) == SCOPE
    store.membership = Membership(scope=SCOPE, active=False)
    with pytest.raises(PermissionDenied):
        service.authenticate("synthetic-token", UUID(int=3))
    store.membership = None
    with pytest.raises(PermissionDenied):
        service.authenticate("synthetic-token", UUID(int=3))
    assert store.calls == 3
    assert [event.outcome for event in store.events] == ["allowed", "denied", "denied"]
    assert "synthetic-user" not in str(store.events)


@pytest.mark.parametrize("value", [None, "", "white space", "x" * 16385, "é"])
def test_malformed_tokens_never_reach_verifier(value):
    store = IdentityFake()
    service, verified = service_for(store)
    with pytest.raises(AuthenticationRequired):
        service.authenticate(value, UUID(int=3))
    verified.verify.assert_not_called()
    assert store.events[-1].outcome == "denied"


def fixture_app(service):
    """Exercise real dependencies on test-only routes; no business endpoints are invented."""
    app = create_app(authentication=service)

    @app.get("/fixture/identity")
    def identity(scope: Annotated[TrustedScope, Depends(request_scope)]):
        return scope

    @app.get("/fixture/object")
    def object_access(scope: Annotated[TrustedScope, Depends(
        require_capability("documents:write", object_access=True))]):
        return scope

    @app.get("/fixture/report")
    def report(scope: Annotated[TrustedScope, Depends(require_capability("reports:read"))]):
        return scope

    return app


def test_api_never_trusts_client_or_token_tenant_and_capability_claims(signing_keys, caplog):
    verifier, http = verifier_for(lambda _: httpx.Response(200, json={"keys": [jwk(signing_keys[0])]}))
    store = IdentityFake()
    app = fixture_app(AuthenticationService(verifier, store, store))
    value = token(signing_keys[0], changes={"tenant_id": str(UUID(int=999)),
                  "principal_id": str(UUID(int=999)), "capabilities": ["reports:read"]})
    with http, TestClient(app) as client:
        headers = {"authorization": "Bearer " + value, "x-tenant-id": str(UUID(int=999)),
                   "x-correlation-id": "attacker-value"}
        response = client.get("/fixture/identity?tenant_id=999", headers=headers)
        assert response.json()["tenant_id"] == str(SCOPE.tenant_id)
        assert response.json()["capabilities"] == ["documents:read"]
        assert str(store.events[-1].correlation_id) == response.headers["x-correlation-id"]
        assert client.get("/fixture/object", headers=headers).status_code == 404
        assert client.get("/fixture/report", headers=headers).status_code == 403
        store.membership = Membership(scope=SCOPE, active=False)
        assert client.get("/fixture/identity", headers=headers).status_code == 403
        assert client.get("/health").status_code == 200
    assert value not in caplog.text
    assert "synthetic-user" not in caplog.text


@pytest.mark.parametrize("headers", [{}, {"authorization": "Basic private"},
    {"authorization": "Bearer "}, [("authorization", "Bearer first"), ("authorization", "Bearer second")]])
def test_api_authentication_errors_are_safe_and_correlated(headers):
    store = IdentityFake()
    service, _ = service_for(store)
    with TestClient(fixture_app(service)) as client:
        response = client.get("/fixture/identity", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["message"] == "Authentication required"
    assert response.json()["correlation_id"] == response.headers["x-correlation-id"]
    assert "private" not in response.text


@pytest.mark.parametrize("invalid", ["expired", "forged", "wrong_audience", "wrong_issuer"])
def test_invalid_signed_tokens_never_resolve_http_membership(
    signing_keys: list[rsa.RSAPrivateKey], invalid: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """Reject invalid signed identities at HTTP entry before consulting membership."""
    verifier, http = verifier_for(lambda _: httpx.Response(
        200, json={"keys": [jwk(signing_keys[0])]}))
    store = IdentityFake()
    changes = {
        "expired": {"exp": NOW},
        "forged": {},
        "wrong_audience": {"aud": "another-api"},
        "wrong_issuer": {"iss": "https://attacker.invalid/"},
    }
    key = signing_keys[1] if invalid == "forged" else signing_keys[0]
    value = token(key, changes=changes[invalid])
    with http, TestClient(fixture_app(AuthenticationService(verifier, store, store))) as client:
        response = client.get("/fixture/identity", headers={"authorization": "Bearer " + value})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {
        "message": "Authentication required",
        "correlation_id": response.headers["x-correlation-id"],
    }
    assert store.calls == 0
    assert len(store.events) == 1
    event = store.events[0]
    assert event.outcome == "denied"
    assert event.scope is None
    assert event.actor_ref is None
    assert str(event.correlation_id) == response.headers["x-correlation-id"]
    for private in (value, "synthetic-user", "attacker.invalid", "another-api"):
        assert private not in response.text
        assert private not in caplog.text
        assert private not in str(store.events)


def test_http_renewal_rotation_and_revocation_use_fresh_membership(
    signing_keys: list[rsa.RSAPrivateKey], caplog: pytest.LogCaptureFixture,
) -> None:
    """Renewed tokens and cached signing keys cannot preserve revoked permissions."""
    clock = [100.0]
    keys = [jwk(signing_keys[0])]
    handler = Mock(side_effect=lambda _: httpx.Response(200, json={"keys": list(keys)}))
    verifier, http = verifier_for(handler, lambda: clock[0])
    store = IdentityFake()
    original = token(signing_keys[0])
    renewed = token(signing_keys[1], kid="two", changes={
        "exp": NOW + 600, "tenant_id": str(UUID(int=999)),
        "capabilities": ["reports:read"],
    })
    with http, TestClient(fixture_app(AuthenticationService(verifier, store, store))) as client:
        first = client.get("/fixture/identity", headers={"authorization": "Bearer " + original})
        assert first.status_code == 200
        assert first.json()["tenant_id"] == str(SCOPE.tenant_id)
        keys[:] = [jwk(signing_keys[1], "two")]
        clock[0] += 31
        headers = {"authorization": "Bearer " + renewed}
        refreshed = client.get("/fixture/identity", headers=headers)
        assert refreshed.status_code == 200
        assert refreshed.json() == first.json()

        # Capability changes apply even while the renewed token and key remain valid.
        store.membership = Membership(scope=TrustedScope(
            tenant_id=SCOPE.tenant_id, principal_id=SCOPE.principal_id,
            capabilities=frozenset({"reports:read"}),
        ), active=True)
        assert client.get("/fixture/report", headers=headers).status_code == 200
        store.membership = Membership(scope=SCOPE, active=True)
        denied = client.get("/fixture/report", headers=headers)
        assert denied.status_code == 403
        store.membership = Membership(scope=SCOPE, active=False)
        revoked = client.get("/fixture/identity", headers=headers)
        assert revoked.status_code == 403
        assert revoked.json()["message"] == "Access denied"
        assert revoked.json()["correlation_id"] == revoked.headers["x-correlation-id"]

        removed_key = client.get("/fixture/identity", headers={"authorization": "Bearer " + original})
        assert removed_key.status_code == 401

    assert store.calls == 5
    assert handler.call_count == 2
    assert [event.outcome for event in store.events] == [
        "allowed", "allowed", "allowed", "allowed", "allowed", "denied", "denied", "denied",
    ]
    for private in (original, renewed, "synthetic-user"):
        assert private not in caplog.text
        assert private not in str(store.events)


def test_missing_identity_setup_and_provider_and_audit_outage_fail_closed():
    with TestClient(fixture_app(None)) as client:
        assert client.get("/fixture/identity").status_code == 503
        assert client.get("/health").status_code == 200
    store = IdentityFake()
    service, verifier = service_for(store)
    verifier.verify.side_effect = ProviderUnavailable()
    with pytest.raises(ProviderUnavailable):
        service.authenticate("synthetic-token", UUID(int=3))
    assert store.events[-1].outcome == "failed"
    verifier.verify.side_effect = None
    broken_audit = Mock()
    broken_audit.append.side_effect = ProviderUnavailable("private-database-detail")
    service = AuthenticationService(verifier, store, broken_audit)
    with TestClient(fixture_app(service)) as client:
        response = client.get("/fixture/identity", headers={"authorization": "Bearer synthetic-token"})
        assert response.status_code == 503
        assert "private" not in response.text


def test_capability_checks_audit_allow_and_denial():
    store = IdentityFake()
    service, _ = service_for(store)
    service.authorize(SCOPE, "documents:read", UUID(int=3))
    with pytest.raises(PermissionDenied):
        service.authorize(SCOPE, "reports:read", UUID(int=3))
    with pytest.raises(InaccessibleObject):
        service.authorize(SCOPE, "reports:read", UUID(int=3), object_access=True)
    assert [event.outcome for event in store.events] == ["allowed", "denied", "denied"]


def test_database_failures_and_untrusted_stored_grants_are_redacted(caplog):
    connector = MagicMock(role=DatabaseRole.APPLICATION)
    conn = connector.pool.connection.return_value.__enter__.return_value
    store = PostgresIdentityStore(connector)
    conn.execute.side_effect = psycopg.OperationalError("private-connection-marker")
    with pytest.raises(ProviderUnavailable) as failure:
        store.resolve(VerifiedIdentity(issuer=ISSUER, subject="synthetic-user"))
    assert "private" not in str(failure.value)
    with pytest.raises(ProviderUnavailable):
        store.append(SecurityEvent(correlation_id=UUID(int=3), action="authentication", outcome="denied"))
    conn.execute.side_effect = None
    conn.execute.return_value.fetchone.return_value = (SCOPE.tenant_id, SCOPE.principal_id,
                                                       ["admin:all"], True)
    with pytest.raises(ProviderUnavailable):
        store.resolve(VerifiedIdentity(issuer=ISSUER, subject="synthetic-user"))
    assert "private-connection-marker" not in caplog.text
    assert "synthetic-user" not in caplog.text


def test_identity_startup_wires_and_closes_application_pool_and_http_client(monkeypatch):
    from hr_intelligence_platform.backend import main

    for name, value in (("HR_OIDC_ISSUER", ISSUER), ("HR_OIDC_AUDIENCE", AUDIENCE),
                        ("HR_OIDC_JWKS_URL", JWKS)):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("APP_DATABASE_URL", "host=127.0.0.1 dbname=synthetic")
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    monkeypatch.delenv("PGSERVICE", raising=False)
    connectors = MagicMock()
    connector = connectors.return_value.__enter__.return_value
    connector.role = DatabaseRole.APPLICATION
    monkeypatch.setattr(main, "open_connector", connectors)
    client_factory = MagicMock()
    monkeypatch.setattr(main.httpx, "Client", client_factory)
    app = create_app()
    with TestClient(app) as client:
        assert app.state.authentication is not None
        assert client.get("/health").status_code == 200
    connectors.assert_called_once_with(DatabaseRole.APPLICATION)
    connectors.return_value.__exit__.assert_called_once()
    client_factory.assert_called_once()
    assert client_factory.call_args.kwargs["trust_env"] is False
    assert client_factory.call_args.kwargs["follow_redirects"] is False
    assert "verify" not in client_factory.call_args.kwargs
    client_factory.return_value.__exit__.assert_called_once()
    assert not hasattr(app.state, "authentication")


def test_partial_identity_setup_fails_before_opening_pools(monkeypatch):
    from hr_intelligence_platform.backend import main

    monkeypatch.setenv("HR_OIDC_ISSUER", ISSUER)
    connector = Mock()
    monkeypatch.setattr(main, "open_connector", connector)
    with pytest.raises(IdentityConfigurationError), TestClient(create_app()):
        pytest.fail("Incomplete identity setup must fail")
    connector.assert_not_called()


def test_rotation_rejects_duplicate_and_weak_public_keys(signing_keys):
    for keys in ([jwk(signing_keys[0]), jwk(signing_keys[0])],
                 [jwk(rsa.generate_private_key(public_exponent=65537, key_size=1024))]):
        verifier, client = verifier_for(lambda _: httpx.Response(200, json={"keys": keys}))
        with client, pytest.raises(ProviderUnavailable):
            verifier.verify(token(signing_keys[0]))


def test_jwks_wall_time_budget_fails_closed(signing_keys):
    moments = iter([100.0, 100.0, 106.0])
    verifier, client = verifier_for(lambda _: httpx.Response(200, json={"keys": [jwk(signing_keys[0])]}),
                                     lambda: next(moments))
    with client, pytest.raises(ProviderUnavailable):
        verifier.verify(token(signing_keys[0]))


@pytest.mark.parametrize("settings", [
    {}, {"APP_DATABASE_URL": "not-a-dsn private-marker"},
    {"APP_DATABASE_URL": "host=remote.invalid dbname=synthetic sslmode=require"},
    {"APP_DATABASE_URL": "host=127.0.0.1 hostaddr=192.0.2.1 dbname=synthetic"},
    {"APP_DATABASE_URL": "host=127.0.0.1 dbname=synthetic", "PGHOSTADDR": "192.0.2.1"},
    {"APP_DATABASE_URL": "service=synthetic host=127.0.0.1 dbname=synthetic"},
])
def test_identity_database_transport_fails_closed_without_exposing_dsn(settings):
    with pytest.raises(ValueError) as failure:
        validate_identity_database_transport(settings)
    assert "private-marker" not in str(failure.value)
    assert "remote.invalid" not in str(failure.value)


def test_identity_database_transport_accepts_loopback_and_verified_tls():
    validate_identity_database_transport({"APP_DATABASE_URL": "host=127.0.0.1 dbname=synthetic"})
    validate_identity_database_transport({"APP_DATABASE_URL": "host=remote.invalid sslmode=verify-full"})


def test_compressed_keys_and_refresh_lock_contention_fail_closed(signing_keys):
    verifier, client = verifier_for(lambda _: httpx.Response(
        200, content=b"", headers={"content-encoding": "gzip"}))
    with client, pytest.raises(ProviderUnavailable):
        verifier.verify(token(signing_keys[0]))
    verifier._lock = Mock()
    verifier._lock.acquire.return_value = False
    with pytest.raises(ProviderUnavailable):
        verifier.verify(token(signing_keys[0]))
    verifier._lock.acquire.assert_called_once_with(timeout=5.0)
