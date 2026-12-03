"""Broker audit persistence through the actual non-owner application DB login."""

from hashlib import sha256
from uuid import UUID

from fastapi.testclient import TestClient
import pytest

from test_identity import identity_database
from hr_intelligence_platform.frontend.auth_server import LoginSettings, create_login_app

pytestmark = pytest.mark.integration


def test_broker_session_access_and_logout_append_redacted_events(identity_database):
    admin, _ = identity_database
    settings = LoginSettings("https://app.test", "https://app.test", "https://id.test",
        "https://id.test/authorize", "https://id.test/token", "https://id.test/keys",
        "synthetic-client", "synthetic-secret", "s" * 32)
    app = create_login_app(settings, clock=lambda: 100)
    handle = app.state.sessions.put({"token": "synthetic-private-access"}, 200)
    headers = {"Authorization": "Bearer " + "s" * 32}
    with TestClient(app, base_url="https://app.test") as browser:
        response = browser.post("/internal/session", json={"handle": handle}, headers=headers)
        assert response.status_code == 200
        correlation = UUID(response.headers["X-Correlation-ID"])
        row = admin.execute("SELECT actor_ref, action, outcome, tenant_id, principal_id "
            "FROM app.authentication_events WHERE correlation_id=%s", (correlation,)).fetchone()
        assert row == (sha256(handle.encode()).hexdigest(), "authorization", "allowed", None, None)
        response = browser.post("/internal/logout", json={"handle": handle}, headers=headers)
        assert response.status_code == 200
        assert browser.post("/internal/session", json={"handle": handle}, headers=headers).status_code == 401
    assert not hasattr(app.state, "audit")
    assert "synthetic-private-access" not in str(admin.execute("SELECT * FROM app.authentication_events").fetchall())
