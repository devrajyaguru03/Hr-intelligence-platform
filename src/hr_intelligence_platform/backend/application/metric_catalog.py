"""Approved v1 reporting semantics and validation without database dependencies."""

from ..domain.errors import PermissionDenied, UnsupportedMetric
from ..domain.identity import TrustedScope
from ..domain.metrics import MetricDefinition, ReportSpec


def metric_catalog(scope: TrustedScope) -> tuple[MetricDefinition, ...]:
    """Return immutable definitions or raise PermissionDenied without reports:read.

    Database reads must additionally recheck current membership and revocation.
    No employee data or SQL identifiers are returned by this local catalog.
    """
    if "reports:read" not in scope.capabilities:
        raise PermissionDenied()
    common = dict(catalog_version="v1", timezone="Asia/Kolkata", minimum_group_size=5,
                  allowed_dimensions=("department", "location"))
    return (
        MetricDefinition(
            metric_id="headcount", unit="people", period_rule="active_at_period_end",
            description="Employees hired on or before period end, whose end date is later or absent.",
            allowed_filters=("department", "location"), **common,
        ),
        MetricDefinition(
            metric_id="leave_usage", unit="days", period_rule="approved_days_in_period",
            description="Approved leave day fractions within the inclusive period, by leave date.",
            allowed_filters=("department", "location", "leave_type"), **common,
        ),
    )


def validate_report(scope: TrustedScope, spec: ReportSpec) -> MetricDefinition:
    """Return the metric or raise PermissionDenied/UnsupportedMetric for invalid requests.

    Only unique, allowlisted groupings and equality filters are supported. Values
    are bounded literal text, never SQL. Execution remains the adapter's concern.
    """
    metric = next((item for item in metric_catalog(scope) if item.metric_id == spec.metric_id), None)
    filters = tuple(item.dimension for item in spec.filters)
    if (metric is None
            or len(set(spec.dimensions)) != len(spec.dimensions)
            or len(set(filters)) != len(filters)
            or not set(spec.dimensions) <= set(metric.allowed_dimensions)
            or not set(filters) <= set(metric.allowed_filters)
            or any(len(item.value) > 128 or "\x00" in item.value
                   for item in spec.filters)):
        raise UnsupportedMetric()
    return metric
