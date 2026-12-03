"""Employee sign-in through real restricted database roles and the public API."""

from hashlib import sha256
import re
from unittest.mock import Mock
from uuid import uuid4

from fastapi import Depends
from fastapi.testclient import TestClient
import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest

from test_identity import identity_database
from test_authorization import login, private_dsn
from hr_intelligence_platform.backend.adapters.employees import PostgresEmployees
from hr_intelligence_platform.backend.adapters.identity import PostgresIdentityStore
from hr_intelligence_platform.backend.adapters.passwords import ArgonPasswords
from hr_intelligence_platform.backend.adapters.provision_employee import provision
from hr_intelligence_platform.backend.api.auth import require_capability
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.employee_login import EmployeeLogin
from hr_intelligence_platform.backend.domain.employees import EmployeeAccount, EmployeeCredentials
from hr_intelligence_platform.backend.domain.errors import AuthenticationRequired, PermissionDenied
from hr_intelligence_platform.backend.main import create_app
from hr_intelligence_platform.frontend.employee_auth import EmployeeSettings, create_employee_app

pytestmark = pytest.mark.integration
PASSWORD = 'synthetic-database-password'


@pytest.fixture
def employee_db(identity_database):
    admin, _ = identity_database
    account = EmployeeAccount(employee_id='TEST-EMP-001', name='Synthetic Test Employee', role='hr_manager',
        tenant_id=uuid4(), principal_id=uuid4(), password_hash=ArgonPasswords().hash(PASSWORD), active=True)
    dbname = admin.info.dbname
    with psycopg.connect(private_dsn('MIGRATION_ROLE_TEST_DATABASE_URL', dbname), autocommit=True) as deploy:
        provision(deploy, account)
    return admin, account


def test_real_broker_api_logout_revocation_and_cross_tenant(employee_db, monkeypatch, caplog):
    admin, account = employee_db
    monkeypatch.setenv('HR_AUTH_MODE', 'employee')
    with login('hr_app') as connector:
        employees, audit = PostgresEmployees(connector), PostgresIdentityStore(connector)
        auth = AuthenticationService(employees, audit, audit)
        employee_login = EmployeeLogin(employees, ArgonPasswords(), audit)
        settings = EmployeeSettings('http://localhost:8502','http://localhost:8501','s' * 32)
        broker = create_employee_app(settings, login_service=employee_login, authentication=auth)
        api = create_app()
        @api.get('/test-scope')
        def scope(value=Depends(require_capability('documents:read'))):
            return {'tenant': str(value.tenant_id), 'principal': str(value.principal_id)}
        with TestClient(broker, base_url='http://localhost:8502') as browser, TestClient(api) as client:
            page = browser.get('/login')
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
            result = browser.post('/login', data={'employee_id':account.employee_id, 'password':PASSWORD, 'csrf':csrf},
                headers={'Origin':'http://localhost:8502'}, follow_redirects=False)
            assert result.status_code == 303
            handle = browser.cookies.get('hr_session')
            internal_headers = {'Authorization':'Bearer ' + 's' * 32}
            credentials = browser.post('/internal/session', json={'handle':handle}, headers=internal_headers)
            assert credentials.status_code == 200
            token = credentials.json()['token']
            headers = {'Authorization':'Bearer ' + token}
            assert client.get('/test-scope', headers=headers).json() == {
                'tenant':str(account.tenant_id), 'principal':str(account.principal_id)}
            # Headers claiming another tenant cannot replace server-owned identity.
            assert client.get('/test-scope', headers={**headers,'X-Tenant-ID':str(uuid4())}).json()['tenant'] == str(account.tenant_id)
            assert client.get('/test-scope').status_code == 401
            assert client.get('/test-scope', headers={'Authorization':'Bearer forged'}).status_code == 401
            admin.execute('UPDATE app.identity_memberships SET revoked_at=clock_timestamp() WHERE subject=%s', (account.employee_id,))
            assert client.get('/test-scope', headers=headers).status_code == 403
            assert browser.post('/internal/session', json={'handle':handle}, headers=internal_headers).status_code == 401
            admin.execute('UPDATE app.identity_memberships SET revoked_at=NULL WHERE subject=%s', (account.employee_id,))
            employee_login.logout(token)
            assert client.get('/test-scope', headers=headers).status_code == 401
            assert PASSWORD not in result.text + caplog.text


def test_account_expiry_disabled_permissions_and_rls_pool_reset(employee_db):
    admin, account = employee_db
    with login('hr_app') as connector:
        employees, audit = PostgresEmployees(connector), PostgresIdentityStore(connector)
        service = EmployeeLogin(employees, ArgonPasswords(), audit)
        auth = AuthenticationService(employees, audit, audit)
        creds = EmployeeCredentials(employee_id=account.employee_id,password=PASSWORD)
        token = service.login(creds, uuid4())
        assert auth.authenticate(token, uuid4()).tenant_id == account.tenant_id
        assert employees.account("' OR true --") is None
        with connector.pool.connection() as conn:
            assert conn.execute('SELECT count(*) FROM app.employee_accounts').fetchone() == (0,)
            assert conn.execute('SELECT count(*) FROM app.employee_sessions').fetchone() == (0,)
            assert not conn.execute("SELECT current_setting('app.employee_id',true)").fetchone()[0]
            assert not conn.execute("SELECT current_setting('app.session_hash',true)").fetchone()[0]
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE app.employee_accounts SET role='hr_manager'")
        admin.execute('UPDATE app.employee_accounts SET active=false WHERE employee_id=%s', (account.employee_id,))
        with pytest.raises(AuthenticationRequired):
            auth.authenticate(token, uuid4())
        with pytest.raises(AuthenticationRequired):
            service.login(creds, uuid4())
        admin.execute('UPDATE app.employee_accounts SET active=true WHERE employee_id=%s', (account.employee_id,))
        admin.execute("UPDATE app.employee_sessions SET expires_at=clock_timestamp()-interval '1 second'")
        with pytest.raises(AuthenticationRequired):
            auth.authenticate(token, uuid4())
        assert PASSWORD not in str(admin.execute('SELECT * FROM app.authentication_events').fetchall())


def test_provisioning_atomic_duplicate_and_other_runtime_roles_denied(employee_db):
    admin, account = employee_db
    dbname = admin.info.dbname
    with psycopg.connect(private_dsn('MIGRATION_ROLE_TEST_DATABASE_URL', dbname), autocommit=True) as deploy:
        with pytest.raises(psycopg.errors.UniqueViolation):
            provision(deploy, account)
    for role in ['hr_ingest','hr_retrieval','hr_reporting']:
        with login(role) as connector, connector.pool.connection() as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute('SELECT * FROM app.employee_accounts')
    assert admin.execute('SELECT count(*) FROM app.employee_accounts').fetchone() == (1,)


def test_test_account_cli_creates_private_password_file(identity_database, monkeypatch, capsys):
    """The shipped CLI creates a usable isolated account without printing its password."""
    import os
    from pathlib import Path
    from hr_intelligence_platform.backend.adapters.provision_employee import main
    admin, original_scope = identity_database
    monkeypatch.setenv('MIGRATION_DATABASE_URL', private_dsn('MIGRATION_ROLE_TEST_DATABASE_URL', admin.info.dbname))
    monkeypatch.setattr('sys.argv', ['provision_employee', '--test-account'])
    assert main() == 0
    stdout = capsys.readouterr().out
    path = Path(stdout.split('Private test credentials saved to: ')[1].strip())
    try:
        assert os.stat(path).st_mode & 0o777 == 0o600
        fields = dict(line.split(': ', 1) for line in path.read_text().splitlines())
        assert fields['Employee ID'] == 'TEST-EMP-001'
        assert fields['Password'] not in stdout
        with login('hr_app') as connector:
            store = PostgresEmployees(connector)
            row = store.account('TEST-EMP-001')
            assert row.tenant_id != original_scope.tenant_id
            token = EmployeeLogin(store, ArgonPasswords(), PostgresIdentityStore(connector)).login(
                EmployeeCredentials(employee_id=fields['Employee ID'],password=fields['Password']),uuid4())
            assert store.verify(token).subject == fields['Employee ID']
    finally:
        path.unlink(missing_ok=True)
