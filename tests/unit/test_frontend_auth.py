"""DEV-102 real Authlib protocol checks with synthetic, signed provider responses."""

from dataclasses import replace
import json
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

from authlib.integrations.starlette_client import OAuth
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx2 as httpx
import jwt
import pytest

from hr_intelligence_platform.frontend.auth_server import (
    LoginSettings, PENDING_COOKIE, SESSION_COOKIE, Vault, create_login_app, _bounded_response,
)

NOW = 2_000_000_000
SETTINGS = LoginSettings("https://app.test", "https://app.test", "https://id.test",
    "https://id.test/authorize", "https://id.test/token", "https://id.test/keys",
    "synthetic-client", "synthetic-client-secret", "s" * 32)
HEADERS = {"Authorization": "Bearer " + "s" * 32}


@pytest.fixture
def provider(monkeypatch):
    import joserfc._rfc7519.claims as claims
    monkeypatch.setattr(claims, "_generate_now", lambda: NOW)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="synthetic", use="sig", alg="RS256")
    data = {"nonce": "", "change": {}, "calls": [], "bad_key": False, "outage": False,
            "oversized": False}

    def handle(request):
        data["calls"].append(request)
        if data["oversized"]:
            return httpx.Response(200, content=b"x" * 262145)
        if data["outage"]:
            return httpx.Response(503, text="private provider diagnostic")
        if request.url.path == "/keys":
            return httpx.Response(200, json={"keys": [jwk]})
        assert request.url == "https://id.test/token"
        form = parse_qs(request.content.decode())
        assert form["grant_type"] == ["authorization_code"]
        assert len(form["code_verifier"][0]) >= 43
        claims = {"iss": SETTINGS.issuer, "sub": "synthetic-user", "aud": SETTINGS.client_id,
                  "iat": NOW - 5, "exp": NOW + 600, "nonce": data["nonce"], **data["change"]}
        signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if data["bad_key"] else key
        return httpx.Response(200, json={"access_token": "private-synthetic-access",
            "token_type": "Bearer", "expires_at": NOW + 300,
            "id_token": jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "synthetic"})})

    oauth = OAuth()
    remote = oauth.register("company", client_id=SETTINGS.client_id,
        client_secret=SETTINGS.client_secret, authorize_url=SETTINGS.authorize_url,
        access_token_url=SETTINGS.token_url, issuer=SETTINGS.issuer, jwks_uri=SETTINGS.jwks_url,
        id_token_signing_alg_values_supported=["RS256"],
        client_kwargs={"scope": "openid", "code_challenge_method": "S256",
                       "event_hooks": {"response": [_bounded_response]},
                       "transport": httpx.MockTransport(handle)})
    clock = [float(NOW)]
    app = create_login_app(SETTINGS, oauth_client=remote, audit=Mock(), clock=lambda: clock[0])
    with TestClient(app, base_url="https://app.test", follow_redirects=False) as browser:
        yield browser, data, clock, app


def begin(browser, data):
    response = browser.get("/login")
    assert response.status_code == 302
    params = parse_qs(urlsplit(response.headers["location"]).query)
    assert params["code_challenge_method"] == ["S256"]
    data["nonce"] = params["nonce"][0]
    return params["state"][0]


def finish(browser, state):
    return browser.get("/callback", params={"code": "synthetic-code", "state": state})


def test_real_oidc_pkce_server_only_tokens_expiry_and_replay(provider, caplog):
    browser, data, clock, _ = provider
    state = begin(browser, data)
    pending = browser.cookies.get(PENDING_COOKIE)
    response = finish(browser, state)
    assert response.status_code == 303
    assert response.headers["location"] == "https://app.test"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie
    assert "private-synthetic-access" not in cookie + response.text + caplog.text
    handle = browser.cookies.get(SESSION_COOKIE)
    assert len(handle) == 43
    result = browser.post("/internal/session", json={"handle": handle}, headers=HEADERS)
    assert result.json() == {"token": "private-synthetic-access"}
    assert result.headers["Cache-Control"] == "no-store"
    browser.cookies.set(PENDING_COOKIE, pending, domain="app.test", path="/")
    assert finish(browser, state).status_code == 401
    clock[0] += 301
    assert browser.post("/internal/session", json={"handle": handle}, headers=HEADERS).status_code == 401


@pytest.mark.parametrize("change", [{"iss": "https://evil.test"}, {"aud": "other-client"},
    {"exp": NOW - 1}, {"nonce": "wrong"}, {"iat": NOW + 500}, {"sub": ""}])
def test_forged_expired_or_mismatched_identity_fails_closed(provider, change, caplog):
    browser, data, *_ = provider
    state = begin(browser, data)
    data["change"] = change
    response = finish(browser, state)
    assert response.status_code == 401
    assert SESSION_COOKIE not in browser.cookies
    assert "private-synthetic-access" not in response.text + caplog.text


def test_invalid_signature_is_rejected(provider):
    browser, data, *_ = provider
    state = begin(browser, data)
    data["bad_key"] = True
    assert finish(browser, state).status_code == 401


def test_missing_and_tampered_state_never_fetch_credentials(provider):
    browser, data, *_ = provider
    assert finish(browser, "missing").status_code == 401
    begin(browser, data)
    assert finish(browser, "tampered").status_code == 401
    assert not data["calls"]


def test_logout_and_reauthentication_revoke_old_session(provider):
    browser, data, *_ = provider
    assert finish(browser, begin(browser, data)).status_code == 303
    old = browser.cookies.get(SESSION_COOKIE)
    begin(browser, data)
    assert browser.post("/internal/session", json={"handle": old}, headers=HEADERS).status_code == 401
    assert finish(browser, begin(browser, data)).status_code == 303
    handle = browser.cookies.get(SESSION_COOKIE)
    assert browser.post("/internal/logout", json={"handle": handle}, headers=HEADERS).status_code == 200
    assert browser.post("/internal/session", json={"handle": handle}, headers=HEADERS).status_code == 401


def test_internal_secret_required_before_body_validation(provider):
    browser, *_ = provider
    for headers in [{}, {"Authorization": "Bearer wrong"}]:
        response = browser.post("/internal/session", json={"handle": "private"}, headers=headers)
        assert response.status_code == 403 and "private" not in response.text
    response = browser.post("/internal/session", json={"handle": "private"}, headers=HEADERS)
    assert response.status_code == 422 and "private" not in response.text
    assert browser.post("/internal/session", content=b"x" * 1025, headers=HEADERS).status_code == 413


def test_provider_failure_has_safe_error(provider, caplog):
    browser, data, *_ = provider
    state = begin(browser, data)
    data["outage"] = True
    response = finish(browser, state)
    assert response.status_code == 401
    assert "private provider diagnostic" not in response.text + caplog.text


def test_oversized_provider_response_is_rejected(provider):
    browser, data, *_ = provider
    state = begin(browser, data)
    data["oversized"] = True
    assert finish(browser, state).status_code == 401


def test_audit_failure_prevents_login_and_token_disclosure(provider):
    browser, data, clock, app = provider
    state = begin(browser, data)
    app.state.audit.append.side_effect = RuntimeError("private storage detail")
    response = finish(browser, state)
    assert response.status_code == 503 and SESSION_COOKIE not in browser.cookies
    assert "private" not in response.text
    handle = app.state.sessions.put({"token": "private-synthetic-access"}, clock[0] + 100)
    response = browser.post("/internal/session", json={"handle": handle}, headers=HEADERS)
    assert response.status_code == 503 and "private" not in response.text


def test_vault_capacity_expiry_consumption_and_separation():
    clock = [0]
    first, second = Vault(lambda: clock[0], capacity=1), Vault(lambda: clock[0])
    handle = first.put({"token": "synthetic"}, 10)
    assert second.get(handle) is None
    with pytest.raises(ValueError):
        first.put({}, 10)
    assert first.get(handle, consume=True) == {"token": "synthetic"}
    assert first.get(handle) is None
    handle = first.put({}, 10)
    clock[0] = 10
    assert first.get(handle) is None
    assert first.put({}, 20)


def test_shutdown_erases_server_credentials():
    app = create_login_app(SETTINGS, audit=Mock(), clock=lambda: NOW)
    with TestClient(app):
        handle = app.state.sessions.put({"token": "synthetic-private"}, NOW + 100)
        assert app.state.sessions.get(handle)
    assert app.state.sessions.get(handle) is None
    assert not hasattr(app.state, "audit")


@pytest.mark.parametrize("field,value", [("authorize_url", "http://id.test"),
    ("token_url", "https://user:private@id.test"), ("jwks_url", "https://id.test/#fragment"),
    ("service_secret", "weak"), ("frontend_url", "https://other.test"),
    ("scope", "email")])
def test_unsafe_settings_fail_at_startup(field, value):
    with pytest.raises(ValueError):
        replace(SETTINGS, **{field: value})
