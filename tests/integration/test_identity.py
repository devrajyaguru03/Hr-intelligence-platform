"""DEV-83 identity storage and audit checks through actual least-privilege logins."""

from pathlib import Path
import json
from typing import Annotated
from unittest.mock import Mock
from uuid import uuid4

import psycopg
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends
from fastapi.testclient import TestClient
import httpx
import jwt
from psycopg.conninfo import conninfo_to_dict
import pytest

from test_authorization import login, private_dsn, ROLE_SETTINGS
from hr_intelligence_platform.backend.adapters.identity import PostgresIdentityStore
from hr_intelligence_platform.backend.adapters.migrations import apply_migrations
from hr_intelligence_platform.backend.adapters.oidc import OidcConfig, OidcVerifier
from hr_intelligence_platform.backend.api.auth import require_capability
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.domain.errors import PermissionDenied
from hr_intelligence_platform.backend.domain.identity import SecurityEvent, TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.main import create_app

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
IDENTITY = VerifiedIdentity(issuer="https://identity.example.test/", subject="synthetic-user")


@pytest.fixture
def identity_database(database, monkeypatch):
    """Migrate with the deployment login; provision only synthetic identities as DBA."""
    admin, dsn = database
    dbname = conninfo_to_dict(dsn)["dbname"]
    with psycopg.connect(private_dsn("MIGRATION_ROLE_TEST_DATABASE_URL", dbname),
                         autocommit=True, connect_timeout=5) as deploy:
        assert apply_migrations(deploy, ROOT / "migrations") == (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)
    tenant, principal = uuid4(), uuid4()
    admin.execute("INSERT INTO app.identity_memberships "
                  "(tenant_id,principal_id,issuer,subject,capabilities) VALUES (%s,%s,%s,%s,%s)",
                  (tenant, principal, IDENTITY.issuer, IDENTITY.subject, ["documents:read"]))
    admin.execute("INSERT INTO app.identity_memberships "
                  "(tenant_id,principal_id,issuer,subject,capabilities) VALUES (%s,%s,%s,%s,%s)",
                  (uuid4(), uuid4(), IDENTITY.issuer, "other-user", ["reports:read"]))
    for _, setting in ROLE_SETTINGS.items():
        monkeypatch.setenv(setting.value, private_dsn(setting.value, dbname))
    return admin, TrustedScope(tenant_id=tenant, principal_id=principal,
                               capabilities=frozenset({"documents:read"}))


def test_identity_membership_revocation_regrant_and_pool_reset(identity_database):
    admin, scope = identity_database
    with login("hr_app") as connector:
        store = PostgresIdentityStore(connector)
        verifier = Mock()
        verifier.verify.return_value = IDENTITY
        service = AuthenticationService(verifier, store, store)
        run = uuid4()
        assert service.authenticate("synthetic-token", run) == scope
        # Even a current token must fail on the next request after membership revocation.
        admin.execute("UPDATE app.identity_memberships SET revoked_at=clock_timestamp() "
                      "WHERE tenant_id=%s AND principal_id=%s", (scope.tenant_id, scope.principal_id))
        with pytest.raises(PermissionDenied):
            service.authenticate("synthetic-token", run)
        admin.execute("UPDATE app.identity_memberships SET revoked_at=NULL,capabilities='{}' "
                      "WHERE tenant_id=%s AND principal_id=%s", (scope.tenant_id, scope.principal_id))
        assert service.authenticate("synthetic-refreshed-token", run).capabilities == frozenset()
        with connector.pool.connection() as conn:
            assert conn.execute("SELECT count(*) FROM app.identity_memberships").fetchone() == (0,)
            assert not conn.execute("SELECT current_setting('app.oidc_subject',true)").fetchone()[0]
            assert not conn.execute("SELECT current_setting('app.oidc_issuer',true)").fetchone()[0]
            assert not conn.execute("SELECT current_setting('app.tenant_id',true)").fetchone()[0]
        events = admin.execute("SELECT outcome FROM app.authentication_events "
                               "WHERE correlation_id=%s ORDER BY occurred_at", (run,)).fetchall()
        assert events == [("allowed",), ("denied",), ("allowed",)]


def test_verified_subjects_keep_distinct_scopes_on_reused_pool(
    identity_database: tuple[psycopg.Connection, TrustedScope],
) -> None:
    """Resolve two synthetic tenants without leaking identity settings across requests."""
    _, scope = identity_database
    other_identity = VerifiedIdentity(issuer=IDENTITY.issuer, subject="other-user")
    with login("hr_app") as connector:
        store = PostgresIdentityStore(connector)
        first = store.resolve(IDENTITY)
        second = store.resolve(other_identity)
        assert first is not None and second is not None
        assert first.scope == scope
        assert second.active
        assert second.scope.tenant_id != scope.tenant_id
        assert second.scope.principal_id != scope.principal_id
        assert second.scope.capabilities == frozenset({"reports:read"})
        assert store.resolve(IDENTITY) == first
        with connector.pool.connection() as conn:
            assert conn.execute("SELECT count(*) FROM app.identity_memberships").fetchone() == (0,)
            assert not conn.execute("SELECT current_setting('app.oidc_subject',true)").fetchone()[0]
            assert not conn.execute("SELECT current_setting('app.oidc_issuer',true)").fetchone()[0]


@pytest.mark.parametrize("issuer,subject", [
    (IDENTITY.issuer, "missing"), ("https://other-issuer.test/", IDENTITY.subject),
    (IDENTITY.issuer, "'; DROP SCHEMA app CASCADE; --"),
])
def test_unknown_forged_and_injection_identity_cannot_resolve(identity_database, issuer, subject):
    _, _scope = identity_database
    with login("hr_app") as connector:
        store = PostgresIdentityStore(connector)
        assert store.resolve(VerifiedIdentity(issuer=issuer, subject=subject)) is None
        assert store.resolve(IDENTITY).active


@pytest.mark.parametrize("role", ["hr_app", "hr_ingest", "hr_retrieval", "hr_reporting"])
def test_runtime_cannot_administer_membership_or_read_modify_audit(identity_database, role):
    _, scope = identity_database
    with login(role) as connector, connector.pool.connection() as conn:
        for statement in (
            "UPDATE app.identity_memberships SET revoked_at=NULL",
            "DELETE FROM app.identity_memberships",
            "TRUNCATE app.identity_memberships",
            "INSERT INTO app.identity_memberships DEFAULT VALUES",
            "SELECT * FROM app.authentication_events",
            "UPDATE app.authentication_events SET outcome='allowed'",
            "DELETE FROM app.authentication_events",
            "TRUNCATE app.authentication_events",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute(statement)
        if role != "hr_app":
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM app.identity_memberships")
            with pytest.raises(ValueError):
                PostgresIdentityStore(connector)
        else:
            # Setting a tenant alone never authorizes the bootstrap identity lookup.
            with conn.transaction():
                conn.execute("SELECT set_config('app.tenant_id',%s,true), "
                             "set_config('app.principal_id',%s,true)",
                             (str(scope.tenant_id), str(scope.principal_id)))
                assert conn.execute("SELECT count(*) FROM app.identity_memberships").fetchone() == (0,)


def test_authentication_audit_is_scoped_redacted_and_append_only(identity_database):
    admin, scope = identity_database
    with login("hr_app") as connector:
        store = PostgresIdentityStore(connector)
        store.append(SecurityEvent(correlation_id=uuid4(), scope=scope,
                                    action="authorization", outcome="allowed"))
        store.append(SecurityEvent(correlation_id=uuid4(), action="authentication", outcome="denied"))
        with connector.transaction(scope.tenant_id, scope.principal_id) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO app.authentication_events "
                             "(event_id,correlation_id,tenant_id,principal_id,action,outcome) "
                             "VALUES (%s,%s,%s,%s,'authentication','allowed')",
                             (uuid4(), uuid4(), uuid4(), scope.principal_id))
    assert admin.execute("SELECT count(*) FROM app.authentication_events").fetchone() == (2,)
    for statement in ("UPDATE app.authentication_events SET outcome='allowed'",
                       "DELETE FROM app.authentication_events", "TRUNCATE app.authentication_events"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            admin.execute(statement)


def test_identity_constraints_reject_ambiguous_bindings_and_unknown_grants(identity_database):
    admin, scope = identity_database
    with pytest.raises(psycopg.errors.UniqueViolation):
        admin.execute("INSERT INTO app.identity_memberships "
                      "(tenant_id,principal_id,issuer,subject) VALUES (%s,%s,%s,%s)",
                      (uuid4(), uuid4(), IDENTITY.issuer, IDENTITY.subject))
    with pytest.raises(psycopg.errors.CheckViolation):
        admin.execute("UPDATE app.identity_memberships SET capabilities=%s "
                      "WHERE tenant_id=%s", (["admin:all"], scope.tenant_id))


def test_signed_token_to_http_scope_and_revocation_end_to_end(identity_database, monkeypatch):
    """Exercise HTTP → real token verification → real role-scoped membership/audit."""
    from datetime import datetime, timezone

    now = 1900000000

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(now, tz=tz or timezone.utc)

    monkeypatch.setattr(jwt.api_jwt, "datetime", FixedDatetime)
    for name in ("HR_OIDC_ISSUER", "HR_OIDC_AUDIENCE", "HR_OIDC_JWKS_URL", "HR_MODELS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    admin, scope = identity_database
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key())), "kid": "one"}
    access_token = jwt.encode({
        "iss": IDENTITY.issuer, "sub": IDENTITY.subject, "aud": "synthetic-api",
        "iat": now - 10, "exp": now + 300, "tenant_id": str(uuid4()),
    }, signing_key, algorithm="RS256", headers={"kid": "one"})
    with login("hr_app") as connector, httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"keys": [public]})
    )) as http:
        store = PostgresIdentityStore(connector)
        verifier = OidcVerifier(OidcConfig(IDENTITY.issuer, "synthetic-api", IDENTITY.issuer + "keys"), http)
        app = create_app(authentication=AuthenticationService(verifier, store, store))

        @app.get("/fixture/protected")
        def protected(current: Annotated[TrustedScope, Depends(require_capability("documents:read"))]):
            return current

        with TestClient(app) as client:
            headers = {"authorization": "Bearer " + access_token}
            response = client.get("/fixture/protected", headers=headers)
            assert response.status_code == 200
            assert response.json()["tenant_id"] == str(scope.tenant_id)
            assert client.get("/fixture/protected").status_code == 401
            admin.execute("UPDATE app.identity_memberships SET revoked_at=clock_timestamp() "
                          "WHERE tenant_id=%s", (scope.tenant_id,))
            assert client.get("/fixture/protected", headers=headers).status_code == 403
    assert admin.execute("SELECT count(*) FROM app.authentication_events").fetchone() == (4,)
