"""DEV-98 numerical and isolation checks against an independent fixture oracle."""

from contextlib import contextmanager
from datetime import date
from itertools import product
from uuid import UUID

import psycopg
import pytest

from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from hr_intelligence_platform.backend.adapters.postgres import PostgresConnector
from hr_intelligence_platform.backend.adapters.reports import PostgresReportReader
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from test_reporting_catalog import reporting
from test_reports import reports
from tests.reporting_oracle import expected_rows, ledger
from tests.unit.test_metric_catalog import spec

pytestmark = pytest.mark.integration
Reports = tuple[PostgresReportReader, TrustedScope, psycopg.Connection, UUID, PostgresConnector]


@pytest.fixture
def numerical_reports(reports: Reports) -> Reports:
    """Replace only disposable fixture facts with two deliberately different ledgers."""
    adapter, scope, admin, other, connector = reports
    for tenant, foreign in ((scope.tenant_id, False), (other, True)):
        admin.execute("DELETE FROM reporting.leave_days WHERE tenant_id=%s", (tenant,))
        admin.execute("DELETE FROM reporting.employees WHERE tenant_id=%s", (tenant,))
        employees, leave = ledger(other=foreign)
        for employee in employees:
            admin.execute("INSERT INTO reporting.employees VALUES (%s,%s,%s,%s,%s,%s)",
                          (tenant, UUID(int=employee.key), employee.hired, employee.ended,
                           employee.department, employee.location))
        for item in leave:
            admin.execute("INSERT INTO reporting.leave_days VALUES (%s,%s,%s,%s,%s,%s)",
                          (tenant, UUID(int=item.employee), item.day, item.kind, item.amount, item.status))
    return reports


def test_metrics_periods_filters_and_groups_match_independent_oracle(numerical_reports: Reports) -> None:
    """Exercise real restricted reads; totals are never obtained from SQL as an oracle."""
    adapter, scope, _, other, _ = numerical_reports
    for foreign, metric, dimensions, period in product(
        (False, True), ("headcount", "leave_usage"),
        ((), ("department",), ("location",), ("department", "location"), ("location", "department")),
        ({"start": "2026-11-01", "end": "2026-11-30"},
         {"start": "2026-11-30", "end": "2026-11-30"},
         {"start": "2026-12-01", "end": "2026-12-01"}),
    ):
        filters = [[], [{"dimension": "department", "value": "Engineering"}],
                   [{"dimension": "department", "value": "Sales"}],
                   [{"dimension": "location", "value": "unknown"}]]
        if metric == "leave_usage":
            filters += [[{"dimension": "leave_type", "value": "annual"}],
                        [{"dimension": "location", "value": "Delhi"},
                         {"dimension": "leave_type", "value": "sick"}]]
        for selected in filters:
            request = spec(metric_id=metric, dimensions=dimensions, period=period, filters=selected)
            active = scope.model_copy(update={"tenant_id": other}) if foreign else scope
            result = adapter.run(active, request)
            expected = expected_rows(*ledger(other=foreign), request)
            actual = {tuple(label.value for label in row.group): row.result for row in result.rows}
            assert actual == expected, (foreign, request)
            assert len(result.rows) == len(expected)  # Duplicate groups cannot hide in a dict.
            assert all(tuple(g.dimension for g in row.group) == request.dimensions for row in result.rows)
            payload = result.model_dump(mode="json")
            assert payload["catalog_version"] == "v1"
            assert payload["spec"] == request.model_dump(mode="json")
            assert payload["unit"] == ("people" if metric == "headcount" else "days")
            assert result.observed_at.utcoffset().total_seconds() == 0


def test_business_date_boundaries_are_independent_of_database_timezone(numerical_reports: Reports) -> None:
    """Curated dates already mean Asia/Kolkata dates; session TZ must not shift them."""
    adapter, scope, _, _, connector = numerical_reports
    try:
        for zone in ("UTC", "Asia/Kolkata", "America/Los_Angeles"):
            with connector.pool.connection() as conn:
                conn.execute("SELECT set_config('TimeZone',%s,false)", (zone,))
            for day in ("2026-10-31", "2026-11-01", "2026-11-30", "2026-12-01"):
                request = spec(metric_id="leave_usage", period={"start": day, "end": day})
                result = adapter.run(scope, request)
                assert {(): row.result for row in result.rows} == expected_rows(*ledger(), request)
                assert result.spec.period.start == date.fromisoformat(day)
    finally:
        with connector.pool.connection() as conn:
            conn.execute("RESET TIME ZONE")


@pytest.mark.parametrize("column", ["days", "status", "leave_date"])
def test_required_null_facts_are_rejected_not_silently_aggregated(numerical_reports: Reports, column: str) -> None:
    """A nullable employment end is valid; missing leave amounts/dates/status are not."""
    adapter, scope, admin, _, _ = numerical_reports
    values = {"days": 1, "status": "approved", "leave_date": date(2026, 11, 25)}
    values[column] = None
    with pytest.raises(psycopg.errors.NotNullViolation):
        admin.execute("INSERT INTO reporting.leave_days VALUES (%s,%s,%s,'annual',%s,%s)",
                      (scope.tenant_id, UUID(int=1), values["leave_date"], values["days"], values["status"]))
    request = spec()
    assert adapter.run(scope, request).rows[0].result == expected_rows(*ledger(), request)[()]


def test_empty_periods_and_small_groups_do_not_become_zero(numerical_reports: Reports) -> None:
    """Four people with many entries remain suppressed; no facts also means no row."""
    adapter, scope, _, _, _ = numerical_reports
    for metric in ("headcount", "leave_usage"):
        for overrides in (
            {"period": {"start": "2025-01-01", "end": "2025-01-31"}},
            {"filters": [{"dimension": "department", "value": "Sales"}]},
        ):
            result = adapter.run(scope, spec(metric_id=metric, **overrides))
            assert result.rows == ()
            assert result.model_dump(mode="json")["rows"] == []
            assert result.catalog_version == "v1"


def test_cancelled_read_rolls_back_and_retry_rechecks_permissions(
    numerical_reports: Reports, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No implicit retry or stale evidence; a caller retry uses a fresh transaction."""
    adapter, scope, admin, _, connector = numerical_reports
    original = connector.transaction
    attempts = []

    @contextmanager
    def cancelled(tenant, principal):
        attempts.append((tenant, principal))
        with original(tenant, principal) as conn:
            conn.execute("SELECT set_config('reporting.department','Sales',true)")
            conn.execute("SET LOCAL statement_timeout='1ms'")
            conn.execute("SELECT pg_sleep(0.05)")
            yield conn

    with monkeypatch.context() as patch:
        patch.setattr(connector, "transaction", cancelled)
        with pytest.raises(ProviderUnavailable, match="Report storage unavailable"):
            adapter.run(scope, spec())
    assert attempts == [(scope.tenant_id, scope.principal_id)]
    retry = adapter.run(scope, spec())
    assert retry.rows[0].result == expected_rows(*ledger(), spec())[()]
    admin.execute("UPDATE app.identity_memberships SET revoked_at=now() WHERE tenant_id=%s",
                  (scope.tenant_id,))
    assert adapter.run(scope, spec()).rows == ()
    with connector.transaction(scope.tenant_id, scope.principal_id) as conn:
        assert conn.execute("SHOW statement_timeout").fetchone() == ("5s",)
        assert conn.execute("SELECT nullif(current_setting('reporting.department',true),'')").fetchone() == (None,)
    assert admin.execute("SELECT outcome FROM app.audit_events WHERE tenant_id=%s ORDER BY occurred_at",
                         (scope.tenant_id,)).fetchall() == [("failed",), ("allowed",), ("allowed",)]
