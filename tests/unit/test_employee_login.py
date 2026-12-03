"""Employee login enforcement without a database or network."""

from dataclasses import replace
from hashlib import sha256
import re
from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from hr_intelligence_platform.backend.adapters.auth_mode import auth_mode
from hr_intelligence_platform.backend.adapters.passwords import ArgonPasswords
from hr_intelligence_platform.backend.application.employee_login import EmployeeLogin
from hr_intelligence_platform.backend.domain.employees import EmployeeAccount, EmployeeCredentials
from hr_intelligence_platform.backend.domain.errors import AuthenticationRequired, PermissionDenied
from hr_intelligence_platform.frontend.employee_auth import EmployeeSettings, create_employee_app
from hr_intelligence_platform.frontend.auth_contract import SESSION_COOKIE

SETTINGS = EmployeeSettings('https://app.test', 'https://app.test', 's' * 32)
HEADERS = {'Authorization': 'Bearer ' + 's' * 32}
PASSWORD = 'synthetic-password-for-tests'


@pytest.fixture
def passwords():
    return ArgonPasswords()


def test_password_hashing_unknown_wrong_and_malformed(passwords):
    encoded = passwords.hash(PASSWORD)
    assert PASSWORD not in encoded
    assert passwords.matches(PASSWORD, encoded)
    assert not passwords.matches('wrong', encoded)
    assert not passwords.matches(PASSWORD, None)
    assert not passwords.matches(PASSWORD, '$argon2id$v=19$m=999999999,t=3,p=4$invalid')
    assert not passwords.matches(PASSWORD, '$argon2id$v=19$m=65536,t=3,p=4$invalid')
    with pytest.raises(ValueError):
        passwords.hash('short')


def test_service_requires_verified_password_active_account_and_audit(passwords):
    account = EmployeeAccount(employee_id='EMP-001', name='Synthetic Employee', role='employee',
        tenant_id=uuid4(), principal_id=uuid4(), password_hash=passwords.hash(PASSWORD), active=True)
    accounts, audit = Mock(), Mock()
    accounts.account.return_value = account
    service = EmployeeLogin(accounts, passwords, audit)
    creds = EmployeeCredentials(employee_id='EMP-001', password=PASSWORD)
    token = service.login(creds, uuid4())
    assert len(token) == 43
    accounts.issue.assert_called_once_with('EMP-001', sha256(token.encode()).hexdigest())
    service.logout(token)
    accounts.revoke.assert_called_once_with(sha256(token.encode()).hexdigest())
    accounts.issue.reset_mock()
    for value in [None, account.model_copy(update={'active': False})]:
        accounts.account.return_value = value
        with pytest.raises(AuthenticationRequired):
            service.login(creds, uuid4())
    accounts.account.return_value = account
    with pytest.raises(AuthenticationRequired):
        service.login(EmployeeCredentials(employee_id='EMP-001', password='wrong'), uuid4())
    audit.append.side_effect = RuntimeError('private audit failure')
    with pytest.raises(RuntimeError):
        service.login(creds, uuid4())
    accounts.issue.assert_not_called()
    assert PASSWORD not in repr(creds) + repr(account) + str(audit.append.call_args_list)


@pytest.mark.parametrize('values', [dict(employee_id="'; DROP TABLE accounts;--", password=PASSWORD),
    dict(employee_id='EMP-001', password='x' * 129),
    dict(employee_id='EMP-001', password=PASSWORD, role='hr_manager'),
    dict(employee_id='EMP-001', password=PASSWORD, tenant_id=str(uuid4()))])
def test_untrusted_identity_and_oversized_input_rejected(values):
    with pytest.raises(ValidationError):
        EmployeeCredentials(**values)


@pytest.fixture
def broker():
    login, auth, clock = Mock(), Mock(), [100.0]
    login.login.return_value = 't' * 43
    app = create_employee_app(SETTINGS, login_service=login, authentication=auth, clock=lambda: clock[0])
    with TestClient(app, base_url='https://app.test') as client:
        yield client, login, auth, clock


def sign_in(client, **changes):
    page = client.get('/login')
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    return client.post('/login', data={'employee_id': 'EMP-001', 'password': PASSWORD, 'csrf': csrf, **changes},
                       headers={'Origin': 'https://app.test'}, follow_redirects=False)


def test_browser_flow_private_cookie_current_permissions_logout_and_expiry(broker, caplog):
    client, login, auth, clock = broker
    response = sign_in(client)
    assert response.status_code == 303 and response.headers['location'] == 'https://app.test'
    assert 'HttpOnly' in response.headers['set-cookie'] and 'Secure' in response.headers['set-cookie']
    handle = client.cookies.get(SESSION_COOKIE)
    assert handle != 't' * 43
    assert 't' * 43 not in response.text + response.headers['set-cookie'] + caplog.text
    assert client.post('/internal/session', json={'handle': handle}, headers=HEADERS).json() == {'token': 't' * 43}
    auth.authenticate.assert_called_with('t' * 43, auth.authenticate.call_args.args[1])
    assert client.post('/internal/logout', json={'handle': handle}, headers=HEADERS).status_code == 200
    login.logout.assert_called_once_with('t' * 43)
    sign_in(client)
    handle = client.cookies.get(SESSION_COOKIE)
    auth.authenticate.side_effect = PermissionDenied()
    assert client.post('/internal/session', json={'handle': handle}, headers=HEADERS).status_code == 401
    auth.authenticate.side_effect = None
    sign_in(client)
    clock[0] += 3601
    auth.authenticate.side_effect = AuthenticationRequired()
    assert client.post('/internal/session', json={'handle': client.cookies.get(SESSION_COOKIE)}, headers=HEADERS).status_code == 401


def test_csrf_origin_missing_identity_and_internal_secret(broker):
    client, login, auth, _ = broker
    assert client.post('/login', data={}, headers={'Origin': 'https://evil.test'}).status_code == 403
    assert client.post('/login', data={'employee_id': 'EMP-001', 'password': PASSWORD, 'csrf': 'fake'},
                       headers={'Origin': 'https://app.test'}).status_code == 403
    login.login.assert_not_called()
    assert client.post('/internal/session', json={'handle': 'h' * 43}).status_code == 403
    assert client.post('/internal/session', json={'handle': 'x'}, headers=HEADERS).status_code == 422
    assert client.post('/login', content='x' * 4097).status_code == 413
    assert client.get('/login?password=private').status_code == 400


def test_browser_form_policy_preserves_origin_without_accepting_null_or_foreign_origins(broker):
    """Normal browser navigation must keep Origin; opaque and forged origins still fail."""
    client, login, _, _ = broker
    page = client.get('/login')
    assert page.headers['Referrer-Policy'] == 'same-origin'
    assert page.headers['Cache-Control'] == 'no-store'
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    form = {'employee_id': 'EMP-001', 'password': PASSWORD, 'csrf': csrf}
    for headers in [{}, {'Origin': 'null'}, {'Origin': 'https://evil.test'}]:
        assert client.post('/login', data=form, headers=headers).status_code == 403
    login.login.assert_not_called()
    assert client.post('/login', data=form, headers={'Origin': 'https://app.test'},
                       follow_redirects=False).status_code == 303
    login.login.assert_called_once()


def test_same_origin_does_not_bypass_missing_cookie_or_replayed_challenge(broker):
    """Origin compatibility retains the cookie-bound single-use CSRF requirement."""
    client, login, _, _ = broker
    page = client.get('/login')
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    form = {'employee_id': 'EMP-001', 'password': PASSWORD, 'csrf': csrf}
    client.cookies.clear()
    assert client.post('/login', data=form, headers={'Origin': 'https://app.test'}).status_code == 403
    login.login.assert_not_called()
    page = client.get('/login')
    form['csrf'] = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    assert client.post('/login', data=form, headers={'Origin': 'https://app.test'},
                       follow_redirects=False).status_code == 303
    assert client.post('/login', data=form, headers={'Origin': 'https://app.test'},
                       follow_redirects=False).status_code == 403


def test_rate_limit_recovery_and_generic_errors(broker, caplog):
    client, login, _, clock = broker
    login.login.side_effect = AuthenticationRequired()
    for _ in range(5):
        response = sign_in(client)
        assert response.status_code == 401
        assert PASSWORD not in response.text + caplog.text
    assert sign_in(client).status_code == 429
    clock[0] += 901
    assert sign_in(client).status_code == 401
    login.login.side_effect = RuntimeError('private password diagnostic')
    response = sign_in(client)
    assert response.status_code == 503 and 'private' not in response.text + caplog.text


def test_audit_failure_blocks_cookie_and_credential_disclosure(broker):
    client, login, _, _ = broker
    login.login.side_effect = RuntimeError('audit unavailable')
    assert sign_in(client).status_code == 503
    assert not client.cookies.get(SESSION_COOKIE)


@pytest.mark.parametrize('field,value', [('public_url','http://remote.test'),
    ('frontend_url','https://other.test'), ('service_secret','short')])
def test_unsafe_settings_rejected(field, value):
    with pytest.raises(ValueError):
        replace(SETTINGS, **{field:value})


def test_explicit_mode_and_missing_configuration(monkeypatch):
    assert auth_mode({}) == 'oidc'
    assert auth_mode({'HR_AUTH_MODE': 'employee'}) == 'employee'
    with pytest.raises(ValueError):
        auth_mode({'HR_AUTH_MODE': 'anything'})
    for name in ['HR_LOGIN_PUBLIC_URL','HR_FRONTEND_URL','HR_LOGIN_SERVICE_SECRET']:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match='configuration'):
        EmployeeSettings.from_environment()
