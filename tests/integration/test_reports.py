"""DEV-96 compiled reports through actual restricted database logins."""

from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest

from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.reports import PostgresReportReader
from hr_intelligence_platform.backend.domain.errors import PermissionDenied, ReportLimitExceeded
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from test_authorization import login
from test_reporting_catalog import reporting
from tests.unit.test_metric_catalog import spec

pytestmark = pytest.mark.integration


@pytest.fixture
def reports(reporting):
    """Use actual reporting reads and separate application-role audit writes."""
    admin, tenant, other, principal = reporting
    with login("hr_reporting") as connector, login("hr_app") as application:
        adapter = PostgresReportReader(connector, PostgresAuditWriter(application))
        scope = TrustedScope(tenant_id=tenant, principal_id=principal,
                             capabilities=frozenset({"reports:read"}))
        yield adapter, scope, admin, other, connector


@pytest.mark.parametrize("metric", ["headcount", "leave_usage"])
@pytest.mark.parametrize("dimensions", [[], ["department"], ["location"],
                                        ["department", "location"], ["location", "department"]])
def test_each_metric_and_grouping_uses_exactly_one_suppressed_level(reports, metric, dimensions) -> None:
    adapter, scope, admin, _, _ = reports
    result = adapter.run(scope, spec(metric_id=metric, dimensions=dimensions))
    assert len(result.rows) == 1
    assert result.rows[0].result == Decimal(5 if "department" in dimensions else 6)
    assert [g.dimension for g in result.rows[0].group] == dimensions
    assert result.unit == ("people" if metric == "headcount" else "days")
    assert result.spec.period == spec().period
    assert admin.execute("SELECT action,outcome FROM app.audit_events WHERE tenant_id=%s",
                         (scope.tenant_id,)).fetchall() == [("access", "allowed")]


@pytest.mark.parametrize("metric", ["headcount", "leave_usage"])
@pytest.mark.parametrize("department,expected", [
    ("Engineering", Decimal(5)), ("Sales", None), ("unknown", None),
    ("'; DROP SCHEMA reporting CASCADE; --", None),
])
def test_filters_apply_before_suppression_and_injection_is_literal(reports, metric, department, expected) -> None:
    adapter, scope, _, _, _ = reports
    filters = [{"dimension": "department", "value": department},
               {"dimension": "location", "value": "Pune"}]
    if metric == "leave_usage":
        filters.append({"dimension": "leave_type", "value": "annual"})
    result = adapter.run(scope, spec(metric_id=metric, filters=filters))
    assert [r.result for r in result.rows] == ([] if expected is None else [expected])
    assert adapter.run(scope, spec()).rows[0].result == Decimal(6)


@pytest.mark.parametrize("mutation", ["revoked", "capability", "membership"])
def test_revoked_access_is_rechecked_despite_stale_scope(reports, mutation) -> None:
    adapter, scope, admin, _, _ = reports
    assert adapter.run(scope, spec()).rows
    statements = {
        "revoked": "UPDATE app.identity_memberships SET revoked_at=now() WHERE tenant_id=%s",
        "capability": "UPDATE app.identity_memberships SET capabilities='{}' WHERE tenant_id=%s",
        "membership": "DELETE FROM app.identity_memberships WHERE tenant_id=%s",
    }
    admin.execute(statements[mutation], (scope.tenant_id,))
    assert adapter.run(scope, spec()).rows == ()


def test_cross_tenant_foreign_principal_and_missing_capability(reports) -> None:
    adapter, scope, admin, other, _ = reports
    admin.execute("DELETE FROM app.identity_memberships WHERE tenant_id=%s", (other,))
    foreign = scope.model_copy(update={"tenant_id": other})
    assert adapter.run(foreign, spec()).rows == ()
    stranger = scope.model_copy(update={"principal_id": uuid4()})
    assert adapter.run(stranger, spec()).rows == ()
    with pytest.raises(PermissionDenied):
        adapter.run(scope.model_copy(update={"capabilities": frozenset()}), spec())
    assert admin.execute("SELECT count(*) FROM app.audit_events WHERE action='denied_access'").fetchone() == (1,)
    assert adapter.run(scope, spec()).rows[0].result == Decimal(6)


def test_pool_reuse_resets_filters_dates_and_preserves_read_only_timeout(reports) -> None:
    adapter, scope, _, _, connector = reports
    filtered = spec(metric_id="leave_usage", filters=[{"dimension": "leave_type", "value": "unknown"}])
    assert adapter.run(scope, filtered).rows == ()
    assert adapter.run(scope, spec()).rows[0].result == Decimal(6)
    with connector.transaction(scope.tenant_id, scope.principal_id) as conn:
        assert conn.execute("SHOW statement_timeout").fetchone() == ("5s",)
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert conn.execute("SELECT nullif(current_setting('reporting.start_date',true),''), "
                            "nullif(current_setting('reporting.leave_type',true),'')").fetchone() == (None, None)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        with connector.transaction(scope.tenant_id, scope.principal_id) as conn:
            conn.execute("INSERT INTO reporting.employees VALUES "
                         "(%s,%s,'2026-01-01',NULL,'Engineering','Pune')", (scope.tenant_id, uuid4()))


def test_100_row_budget_is_enforced_in_real_view(reports) -> None:
    adapter, scope, admin, _, _ = reports
    # 100 departments of five employees plus existing Engineering = 101 groups.
    admin.execute("INSERT INTO reporting.employees "
                  "SELECT %s,gen_random_uuid(),'2026-01-01'::date,NULL, "
                  "'Synthetic-' || g::text,'Pune' "
                  "FROM generate_series(1,100) g CROSS JOIN generate_series(1,5) e",
                  (scope.tenant_id,))
    with pytest.raises(ReportLimitExceeded):
        adapter.run(scope, spec(dimensions=["department"]))
    admin.execute("DELETE FROM reporting.employees WHERE tenant_id=%s AND department='Synthetic-100'",
                  (scope.tenant_id,))
    assert len(adapter.run(scope, spec(dimensions=["department"])).rows) == 100
    # Overflow must not poison a pooled connection or change the total-only path.
    assert adapter.run(scope, spec()).rows[0].result == Decimal(501)
