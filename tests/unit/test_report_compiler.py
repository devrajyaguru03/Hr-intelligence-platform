"""DEV-96 static compilation, bounded execution, and private error contracts."""

from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from unittest.mock import Mock

import psycopg
from psycopg_pool import PoolTimeout
from pydantic import ValidationError
import pytest

from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
from hr_intelligence_platform.backend.adapters.report_compiler import compile_report
from hr_intelligence_platform.backend.adapters.reports import PostgresReportReader
from hr_intelligence_platform.backend.domain.errors import (
    PermissionDenied, ProviderUnavailable, ReportLimitExceeded, UnsupportedMetric,
)
from hr_intelligence_platform.backend.domain.metrics import ReportSpec
from test_metric_catalog import scope, spec


@pytest.mark.parametrize("metric", ["headcount", "leave_usage"])
@pytest.mark.parametrize("dimensions,flags", [
    ([], (1, 1)), (["department"], (0, 1)), (["location"], (1, 0)),
    (["department", "location"], (0, 0)), (["location", "department"], (0, 0)),
])
def test_static_statements_select_one_grouping_level(metric, dimensions, flags) -> None:
    plan = compile_report(scope(), spec(metric_id=metric, dimensions=dimensions))
    assert "reporting." + metric + "_v1" in plan.statement
    assert plan.parameters == flags
    assert plan.settings == ("2026-11-01", "2026-11-30", "", "", "")
    assert "LIMIT 101" in plan.statement
    assert "ORDER BY" in plan.statement
    assert "JOIN" not in plan.statement


def test_hostile_filter_is_only_a_bound_literal() -> None:
    hostile = "'; DROP SCHEMA reporting CASCADE; --"
    request = spec(filters=[{"dimension": "department", "value": hostile}])
    plan = compile_report(scope(), request)
    assert plan.statement == compile_report(scope(), spec()).statement
    assert hostile not in plan.statement
    assert plan.settings[2] == hostile
    assert hostile not in repr(plan)


@pytest.mark.parametrize("overrides", [
    {"metric_id": "salary"}, {"dimensions": ["employee_id"]},
    {"dimensions": ["department", "department"]},
    {"filters": [{"dimension": "leave_type", "value": "annual"}]},
    {"filters": [{"dimension": "department", "value": "x" * 129}]},
    {"filters": [{"dimension": "department", "value": "a\u0000b"}]},
    {"filters": [{"dimension": "department", "value": "a"}] * 2},
])
def test_invalid_catalog_requests_are_rejected(overrides) -> None:
    with pytest.raises(UnsupportedMetric):
        compile_report(scope(), spec(**overrides))


@pytest.mark.parametrize("overrides", [
    {"metric_id": "headcount; DROP TABLE x"}, {"period": None},
    {"period": {"start": "2026-12-01", "end": "2026-11-01"}},
    {"dimensions": ["department;--"]},
])
def test_untrusted_models_cannot_bypass_boundary_validation(overrides) -> None:
    constructed = ReportSpec.model_construct(**{**spec().model_dump(), **overrides})
    with pytest.raises(ValidationError):
        compile_report(scope(), constructed)


@pytest.mark.parametrize("overrides", [
    {"joins": ["employees"]}, {"tenant_id": "foreign"}, {"limit": 10000},
    {"filters": [{"dimension": "department", "value": "\ud800"}]},
])
def test_extra_fields_and_invalid_unicode_fail_at_request_boundary(overrides) -> None:
    with pytest.raises(ValidationError):
        spec(**overrides)


def record(*, value=Decimal(6), department=None, location=None, flags=(1, 1), unit="people"):
    """Return one synthetic approved-view record."""
    return (date(2026, 11, 1), date(2026, 11, 30), department, location, *flags, value, unit)


def reader(records=None, *, error=None):
    """Return an adapter with a scoped fake connector and content-free audit sink."""
    connector, conn, audit = Mock(), Mock(), Mock()
    connector.role = DatabaseRole.REPORTING
    cursor = Mock()
    cursor.fetchmany.return_value = [record()] if records is None else records
    conn.execute.return_value = cursor
    conn.execute.side_effect = error

    @contextmanager
    def transaction(tenant, principal):
        yield conn

    connector.transaction.side_effect = transaction
    return PostgresReportReader(connector, audit), connector, conn, audit


def test_execution_binds_settings_and_returns_exact_evidence_after_transaction() -> None:
    adapter, connector, conn, audit = reader()
    result = adapter.run(scope(), spec())
    connector.transaction.assert_called_once_with(scope().tenant_id, scope().principal_id)
    assert result.spec == spec()
    assert result.catalog_version == "v1"
    assert result.unit == "people" and result.rows[0].result == Decimal(6)
    assert result.observed_at.utcoffset().total_seconds() == 0
    settings, query = conn.execute.call_args_list
    assert "set_config" in settings.args[0]
    assert settings.args[1] == ("2026-11-01", "2026-11-30", "", "", "")
    assert query.args[1] == (1, 1)
    conn.execute.return_value.fetchmany.assert_called_once_with(101)
    event = audit.append.call_args.args[1]
    assert event.outcome == "allowed" and event.evidence_ids == ()


@pytest.mark.parametrize("method", ["catalog", "run"])
def test_missing_capability_is_denied_before_database_access(method) -> None:
    adapter, connector, _, audit = reader()
    with pytest.raises(PermissionDenied):
        getattr(adapter, method)(scope(allowed=False), *([spec()] if method == "run" else []))
    connector.transaction.assert_not_called()
    assert audit.append.call_args.args[1].action == "denied_access"


def test_invalid_request_does_not_execute_sql() -> None:
    adapter, connector, conn, audit = reader()
    with pytest.raises(UnsupportedMetric):
        adapter.run(scope(), spec(metric_id="salary"))
    conn.execute.assert_not_called()
    connector.transaction.assert_not_called()
    assert audit.append.call_args.args[1].outcome == "failed"


def test_empty_and_suppressed_results_remain_empty() -> None:
    adapter, _, _, _ = reader([])
    assert adapter.run(scope(), spec()).rows == ()


def test_100_rows_are_allowed_and_101_are_rejected_without_truncation() -> None:
    adapter, _, _, _ = reader([record(department=str(i), flags=(0, 1)) for i in range(100)])
    request = spec(dimensions=["department"])
    assert len(adapter.run(scope(), request).rows) == 100
    adapter, _, _, audit = reader([record()] * 101)
    with pytest.raises(ReportLimitExceeded):
        adapter.run(scope(), spec())
    assert audit.append.call_args.args[1].outcome == "failed"


@pytest.mark.parametrize("bad", [
    record(value=Decimal("NaN")), record(value=Decimal("Infinity")), record(value=Decimal(-1)),
    record(value=Decimal("5.5")), record(value=Decimal(4)), record(value="private HR"),
    record(unit="salary"), record(flags=(0, 1)), record(department="unrequested"),
    (date(2026, 10, 1), *record()[1:]), (1,),
])
def test_invalid_database_rows_fail_safely(bad) -> None:
    adapter, _, _, audit = reader([bad])
    with pytest.raises(ProviderUnavailable) as failure:
        adapter.run(scope(), spec())
    assert "private" not in str(failure.value)
    assert audit.append.call_args.args[1].outcome == "failed"


def test_group_order_and_decimal_leave_are_preserved() -> None:
    adapter, _, _, _ = reader([record(value=Decimal("0.75"), department="Engineering",
                                     location="Pune", flags=(0, 0), unit="days")])
    result = adapter.run(scope(), spec(metric_id="leave_usage", dimensions=["location", "department"]))
    assert [(g.dimension, g.value) for g in result.rows[0].group] == [
        ("location", "Pune"), ("department", "Engineering"),
    ]
    assert result.rows[0].result == Decimal("0.75")


@pytest.mark.parametrize("error", [psycopg.OperationalError, psycopg.errors.QueryCanceled, PoolTimeout])
def test_storage_errors_never_expose_private_details(error, caplog) -> None:
    adapter, _, _, audit = reader(error=error("private credential and employee data"))
    with pytest.raises(ProviderUnavailable) as failure:
        adapter.run(scope(), spec())
    assert str(failure.value) == "Report storage unavailable"
    assert "private" not in caplog.text
    assert "private" not in repr(audit.append.call_args)


def test_audit_failure_prevents_returning_evidence() -> None:
    adapter, _, _, audit = reader()
    audit.append.side_effect = ProviderUnavailable()
    with pytest.raises(ProviderUnavailable):
        adapter.run(scope(), spec())


def test_catalog_is_audited_without_database_or_hr_content() -> None:
    adapter, connector, _, audit = reader()
    assert len(adapter.catalog(scope())) == 2
    connector.transaction.assert_not_called()
    assert audit.append.call_args.args[1].outcome == "allowed"


@pytest.mark.parametrize("role", [DatabaseRole.APPLICATION, DatabaseRole.INGESTION, DatabaseRole.RETRIEVAL])
def test_wrong_database_role_is_rejected(role) -> None:
    with pytest.raises(ValueError):
        PostgresReportReader(Mock(role=role), Mock())
