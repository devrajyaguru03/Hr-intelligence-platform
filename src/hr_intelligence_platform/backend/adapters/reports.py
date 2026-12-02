"""Bounded reporting through approved views, current RLS, and mandatory audit."""

from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from time import monotonic
from typing import TypeVar
from uuid import uuid4

import psycopg
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from .postgres import DatabaseRole, PostgresConnector
from .report_compiler import BIND_REPORT_SETTINGS, MAX_REPORT_ROWS, CompiledReport, compile_report
from ..application.metric_catalog import metric_catalog
from ..application.ports import AuditWriter
from ..domain.audit import AuditEvent
from ..domain.errors import PermissionDenied, ProviderUnavailable, ReportLimitExceeded
from ..domain.evidence import ReportEvidence
from ..domain.identity import TrustedScope
from ..domain.metrics import DimensionValue, MetricDefinition, ReportRow, ReportSpec

T = TypeVar("T")


def _rows(plan: CompiledReport, records: list[tuple]) -> tuple[ReportRow, ...]:
    if len(records) > MAX_REPORT_ROWS:
        raise ReportLimitExceeded("Narrow the report period or filters")
    result = []
    for record in records:
        if len(record) != 8:
            raise ProviderUnavailable()
        start, end, department, location, department_total, location_total, value, unit = record
        labels = {"department": department, "location": location}
        if ((start, end) != (plan.spec.period.start, plan.spec.period.end)
                or (department_total, location_total) != plan.parameters
                or unit != plan.metric.unit
                or not isinstance(value, Decimal) or not value.is_finite() or value <= 0
                or (unit == "people" and (value < plan.metric.minimum_group_size
                                         or value != value.to_integral_value()))
                or any(labels[name] is not None for name in labels if name not in plan.spec.dimensions)
                or any(not isinstance(labels[name], str) or not labels[name].strip()
                       or len(labels[name]) > 128 for name in plan.spec.dimensions)):
            raise ProviderUnavailable()
        result.append(ReportRow(
            group=tuple(DimensionValue(dimension=name, value=labels[name])
                        for name in plan.spec.dimensions), result=value,
        ))
    return tuple(result)


class PostgresReportReader:
    """Implement ReportReader using a reporting pool and separate audit writer.

    Inject both at the composition root. No raw query or connection is exposed
    to agents. Empty and privacy-suppressed results both remain empty, never zero.
    """

    def __init__(self, connector: PostgresConnector, audit: AuditWriter) -> None:
        """Require the read-only reporting role or raise ValueError."""
        if connector.role != DatabaseRole.REPORTING:
            raise ValueError("Report reads require the reporting database role")
        self._connector = connector
        self._audit = audit

    def _read(self, scope: TrustedScope, operation: Callable[[], T]) -> T:
        started = monotonic()
        outcome = "failed"
        try:
            if "reports:read" not in scope.capabilities:
                raise PermissionDenied()
            result = operation()
            outcome = "allowed"
            return result
        except PermissionDenied:
            outcome = "denied"
            raise
        except (psycopg.Error, PoolTimeout, ValidationError, IndexError, TypeError, ValueError):
            raise ProviderUnavailable("Report storage unavailable") from None
        finally:
            self._audit.append(scope, AuditEvent(
                correlation_id=uuid4(), action="denied_access" if outcome == "denied" else "access",
                outcome=outcome, latency_ms=min(2_147_483_647, int((monotonic() - started) * 1000)),
            ))

    def catalog(self, scope: TrustedScope) -> tuple[MetricDefinition, ...]:
        """Return public catalog semantics; deny missing capability and audit access.

        This metadata contains no employee data. Current database membership is
        independently enforced by the views on every run, including revocation.
        """
        return self._read(scope, lambda: metric_catalog(scope))

    def run(self, scope: TrustedScope, spec: ReportSpec) -> ReportEvidence:
        """Return validated evidence under current database authorization.

        Raise PermissionDenied/UnsupportedMetric before SQL for disallowed input,
        ReportLimitExceeded above 100 rows, or ProviderUnavailable for storage,
        timeout, malformed result, or audit failure. No partial total is returned.
        """
        def operation() -> ReportEvidence:
            plan = compile_report(scope, spec)
            with self._connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                conn.execute(BIND_REPORT_SETTINGS, plan.settings)
                records = conn.execute(plan.statement, plan.parameters).fetchmany(MAX_REPORT_ROWS + 1)
                rows = _rows(plan, records)
            return ReportEvidence(spec=plan.spec, catalog_version=plan.metric.catalog_version,
                                  unit=plan.metric.unit, rows=rows,
                                  observed_at=datetime.now(timezone.utc))
        return self._read(scope, operation)
