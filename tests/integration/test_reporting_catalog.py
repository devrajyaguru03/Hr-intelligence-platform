"""DEV-95 totals and view security through the actual reporting login."""

from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest

from test_authorization import login, private_dsn, ROLE_SETTINGS
from hr_intelligence_platform.backend.adapters.migrations import apply_migrations

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def reporting(database, monkeypatch):
    """Install as non-bypass migrator and seed independently countable fake facts."""
    admin, dsn = database
    dbname = conninfo_to_dict(dsn)["dbname"]
    with psycopg.connect(private_dsn("MIGRATION_ROLE_TEST_DATABASE_URL", dbname),
                         autocommit=True, connect_timeout=5) as deploy:
        apply_migrations(deploy, ROOT / "migrations")
    tenant, other, principal = uuid4(), uuid4(), uuid4()
    for scoped_tenant in (tenant, other):
        admin.execute("INSERT INTO app.identity_memberships "
                      "(tenant_id,principal_id,issuer,subject,capabilities) "
                      "VALUES (%s,%s,'https://synthetic.example',%s,ARRAY['reports:read'])",
                      (scoped_tenant, principal, str(scoped_tenant)))
        for index in range(6):
            employee = uuid4()
            admin.execute("INSERT INTO reporting.employees VALUES "
                          "(%s,%s,'2026-01-01',NULL,%s,'Pune')",
                          (scoped_tenant, employee, "Engineering" if index < 5 else "Sales"))
            admin.execute("INSERT INTO reporting.leave_days VALUES "
                          "(%s,%s,'2026-11-15','annual',%s,'approved')",
                          (scoped_tenant, employee, Decimal('0.5') if index == 0 else Decimal(1)))
            if index == 0:
                for day, status, amount in [
                    ('2026-11-01', 'approved', '0.25'), ('2026-11-30', 'approved', '0.25'),
                    ('2026-10-31', 'approved', '0.75'), ('2026-12-01', 'approved', '0.75'),
                    ('2026-11-11', 'cancelled', '1'), ('2026-11-12', 'rejected', '1'),
                ]:
                    admin.execute("INSERT INTO reporting.leave_days VALUES "
                                  "(%s,%s,%s,'annual',%s,%s)",
                                  (scoped_tenant, employee, date.fromisoformat(day), Decimal(amount), status))
    for setting in ROLE_SETTINGS.values():
        monkeypatch.setenv(setting.value, private_dsn(setting.value, dbname))
    return admin, tenant, other, principal


def bind_period(conn: psycopg.Connection, start: str = '2026-11-01',
                end: str = '2026-11-30', *, department: str = '',
                location: str = '', leave_type: str = '') -> None:
    """Bind literal report values transaction-locally; never construct query SQL."""
    conn.execute("SELECT set_config('reporting.start_date',%s,true), "
                 "set_config('reporting.end_date',%s,true), "
                 "set_config('reporting.department',%s,true), "
                 "set_config('reporting.location',%s,true), "
                 "set_config('reporting.leave_type',%s,true)",
                 (start, end, department, location, leave_type))


def totals(conn: psycopg.Connection) -> tuple[list, list]:
    """Read only the grand total from each of the two static approved views."""
    return (
        conn.execute("SELECT result,unit FROM reporting.headcount_v1 "
                     "WHERE department_total=1 AND location_total=1").fetchall(),
        conn.execute("SELECT result,unit FROM reporting.leave_usage_v1 "
                     "WHERE department_total=1 AND location_total=1").fetchall(),
    )


def test_actual_login_totals_boundaries_groups_and_filter_before_suppression(reporting) -> None:
    _, tenant, _, principal = reporting
    with login('hr_reporting') as connector, connector.transaction(tenant, principal) as conn:
        bind_period(conn)
        assert totals(conn) == ([(Decimal(6), 'people')], [(Decimal(6), 'days')])
        assert conn.execute("SELECT department,result FROM reporting.headcount_v1 "
                            "WHERE department_total=0 AND location_total=1").fetchall() == [
            ('Engineering', Decimal(5)),
        ]
        bind_period(conn, department='Engineering')
        assert totals(conn) == ([(Decimal(5), 'people')], [(Decimal(5), 'days')])
        bind_period(conn, department='Sales')
        assert totals(conn) == ([], [])
        bind_period(conn, leave_type='annual')
        assert totals(conn) == ([], [(Decimal(6), 'days')])
        bind_period(conn, leave_type='unknown')
        assert totals(conn) == ([], [])
        bind_period(conn, location='unknown')
        assert totals(conn) == ([], [])


@pytest.mark.parametrize('mutation', ['revoke', 'capability', 'delete'])
def test_membership_changes_apply_on_next_read_in_same_transaction(reporting, mutation: str) -> None:
    admin, tenant, _, principal = reporting
    with login('hr_reporting') as connector, connector.transaction(tenant, principal) as conn:
        bind_period(conn)
        assert totals(conn)[0]
        statements = {
            'revoke': "UPDATE app.identity_memberships SET revoked_at=now() WHERE tenant_id=%s",
            'capability': "UPDATE app.identity_memberships SET capabilities='{}' WHERE tenant_id=%s",
            'delete': "DELETE FROM app.identity_memberships WHERE tenant_id=%s",
        }
        admin.execute(statements[mutation], (tenant,))
        assert totals(conn) == ([], [])


@pytest.mark.parametrize('scope_kind', ['missing', 'tenant', 'principal', 'stranger', 'foreign', 'malicious'])
def test_missing_wrong_and_hostile_scope_has_no_rows(reporting, scope_kind: str) -> None:
    admin, tenant, other, principal = reporting
    # Only this tenant grants the principal reporting permission for this test.
    admin.execute("DELETE FROM app.identity_memberships WHERE tenant_id=%s", (other,))
    with login('hr_reporting') as connector, connector.pool.connection() as conn, conn.transaction():
        bind_period(conn)
        scopes = {
            'missing': ('', ''), 'tenant': ('', str(principal)),
            'principal': (str(tenant), ''), 'stranger': (str(tenant), str(uuid4())),
            'foreign': (str(other), str(principal)), 'malicious': ("'; DROP SCHEMA app; --", 'invalid'),
        }
        conn.execute("SELECT set_config('app.tenant_id',%s,true), "
                     "set_config('app.principal_id',%s,true)", scopes[scope_kind])
        assert totals(conn) == ([], [])


@pytest.mark.parametrize('start,end', [('', ''), ('2026-12-01', '2026-11-01'),
                                     ('infinity', 'infinity'), ('2026-02-30', '2026-11-30'),
                                     ("'; DROP SCHEMA reporting; --", '2026-11-30')])
def test_invalid_period_fails_closed(reporting, start: str, end: str) -> None:
    _, tenant, _, principal = reporting
    with login('hr_reporting') as connector, connector.transaction(tenant, principal) as conn:
        bind_period(conn, start, end)
        assert totals(conn) == ([], [])


def test_filter_injection_is_literal_and_pooled_settings_do_not_leak(reporting) -> None:
    _, tenant, other, principal = reporting
    with login('hr_reporting') as connector:
        with connector.transaction(tenant, principal) as conn:
            bind_period(conn, department="'; DROP SCHEMA reporting CASCADE; --")
            assert totals(conn) == ([], [])
        with connector.transaction(other, principal) as conn:
            # A new request with no period never inherits the last request's dates.
            assert totals(conn) == ([], [])
            bind_period(conn)
            assert totals(conn)[0] == [(Decimal(6), 'people')]
        with pytest.raises(RuntimeError):
            with connector.transaction(tenant, principal) as conn:
                bind_period(conn, department='Engineering')
                raise RuntimeError('synthetic rollback')
        with connector.transaction(tenant, principal) as conn:
            assert totals(conn) == ([], [])
            bind_period(conn)
            assert totals(conn)[0] == [(Decimal(6), 'people')]


def test_hiring_and_end_dates_are_exclusive_and_small_groups_count_people(reporting) -> None:
    admin, tenant, _, principal = reporting
    for hired, ended in [('2026-11-30', None), ('2026-12-01', None),
                         ('2026-01-01', '2026-11-30'), ('2026-01-01', '2026-12-01')]:
        admin.execute("INSERT INTO reporting.employees VALUES (%s,%s,%s,%s,'Sales','Pune')",
                      (tenant, uuid4(), date.fromisoformat(hired), date.fromisoformat(ended) if ended else None))
    employee = admin.execute("SELECT employee_id FROM reporting.employees "
                             "WHERE tenant_id=%s AND department='Sales' AND hired_on='2026-01-01' "
                             "AND ended_on IS NULL", (tenant,)).fetchone()[0]
    for day in range(1, 8):
        admin.execute("INSERT INTO reporting.leave_days VALUES (%s,%s,%s,'annual',1,'approved')",
                      (tenant, employee, date(2026, 11, day)))
    with login('hr_reporting') as connector, connector.transaction(tenant, principal) as conn:
        bind_period(conn)
        assert totals(conn)[0] == [(Decimal(8), 'people')]
        bind_period(conn, department='Sales')
        assert totals(conn) == ([], [])


@pytest.mark.parametrize('role', ['hr_app', 'hr_ingest', 'hr_retrieval', 'hr_reporting'])
def test_only_reporting_views_are_granted_and_ownership_is_safe(reporting, role: str) -> None:
    admin, tenant, _, principal = reporting
    assert admin.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                         "JOIN pg_roles r ON r.oid=c.relowner WHERE n.nspname='reporting' "
                         "AND (r.rolsuper OR r.rolbypassrls OR r.rolname<>'hr_migrator')").fetchone() == (0,)
    attempts = ['SELECT * FROM reporting.employees', 'SELECT * FROM reporting.leave_days',
                'UPDATE reporting.employees SET department=\'stolen\'',
                'SELECT employee_id FROM reporting.headcount_v1',
                'SELECT * FROM app.identity_memberships',
                'ALTER TABLE reporting.employees DISABLE ROW LEVEL SECURITY']
    if role != 'hr_reporting':
        attempts += ['SELECT * FROM reporting.headcount_v1', 'SELECT * FROM reporting.leave_usage_v1']
    else:
        # Column metadata itself contains no individual or tenant identifiers.
        columns = admin.execute("SELECT column_name FROM information_schema.columns "
                                "WHERE table_schema='reporting' AND table_name='headcount_v1'").fetchall()
        assert {c[0] for c in columns} == {'period_start', 'period_end', 'department', 'location',
                                          'department_total', 'location_total', 'result', 'unit'}
    with login(role) as connector:
        for statement in attempts:
            # hr_app legitimately has a separately scoped identity bootstrap read.
            if role == 'hr_app' and statement == 'SELECT * FROM app.identity_memberships':
                continue
            # Verify database grants independently of the connector's read-only guard.
            with connector.pool.connection() as conn, conn.transaction():
                conn.execute("SELECT set_config('app.tenant_id',%s,true), "
                             "set_config('app.principal_id',%s,true)", (str(tenant), str(principal)))
                with pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.UndefinedColumn)):
                    conn.execute(statement)


def test_sources_reject_invalid_days_dates_and_cross_tenant_references(reporting) -> None:
    admin, tenant, other, _ = reporting
    employee = admin.execute("SELECT employee_id FROM reporting.employees WHERE tenant_id=%s LIMIT 1",
                             (tenant,)).fetchone()[0]
    for days, status in [(0, 'approved'), (Decimal('1.01'), 'approved'), (1, 'pending')]:
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute("INSERT INTO reporting.leave_days VALUES "
                          "(%s,%s,'2026-11-20','annual',%s,%s)", (tenant, employee, days, status))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        admin.execute("INSERT INTO reporting.leave_days VALUES "
                      "(%s,%s,'2026-11-20','annual',1,'approved')", (other, employee))


def test_forced_rls_survives_accidental_source_grant(reporting) -> None:
    """Even an accidental SELECT grant must not expose employee-level rows."""
    admin, tenant, _, principal = reporting
    assert admin.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                         "WHERE n.nspname='reporting' AND c.relkind='r' "
                         "AND c.relrowsecurity AND c.relforcerowsecurity").fetchone() == (2,)
    admin.execute("GRANT SELECT ON reporting.employees, reporting.leave_days TO hr_reporting")
    with login('hr_reporting') as connector, connector.transaction(tenant, principal) as conn:
        bind_period(conn)
        assert conn.execute("SELECT * FROM reporting.employees").fetchall() == []
        assert conn.execute("SELECT * FROM reporting.leave_days").fetchall() == []
        assert totals(conn)[0] == [(Decimal(6), 'people')]
