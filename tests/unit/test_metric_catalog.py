"""Offline DEV-95 catalog semantics and hostile report arguments."""

from uuid import UUID

from pydantic import ValidationError
import pytest

from hr_intelligence_platform.backend.application.metric_catalog import metric_catalog, validate_report
from hr_intelligence_platform.backend.domain.errors import PermissionDenied, UnsupportedMetric
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.metrics import ReportSpec


def scope(*, allowed: bool = True) -> TrustedScope:
    """Return a synthetic verified identity with optional reporting capability."""
    return TrustedScope(tenant_id=UUID(int=1), principal_id=UUID(int=2),
                        capabilities=frozenset({"reports:read"}) if allowed else frozenset())


def test_catalog_is_versioned_immutable_and_has_explicit_semantics() -> None:
    entries = metric_catalog(scope())
    assert [(m.metric_id, m.unit, m.period_rule) for m in entries] == [
        ("headcount", "people", "active_at_period_end"),
        ("leave_usage", "days", "approved_days_in_period"),
    ]
    for metric in entries:
        assert metric.catalog_version == "v1"
        assert metric.timezone == "Asia/Kolkata"
        assert metric.minimum_group_size == 5
        assert metric.allowed_dimensions == ("department", "location")
        assert (metric.filter_operator, metric.filter_value_type) == ("eq", "text")
        with pytest.raises(ValidationError):
            metric.unit = "days"


def test_catalog_and_validation_deny_missing_permission() -> None:
    with pytest.raises(PermissionDenied):
        metric_catalog(scope(allowed=False))
    with pytest.raises(PermissionDenied):
        validate_report(scope(allowed=False), spec())


def spec(**overrides: object) -> ReportSpec:
    """Build a typed request with inclusive synthetic dates."""
    return ReportSpec.model_validate({
        "metric_id": "headcount", "period": {"start": "2026-11-01", "end": "2026-11-30"},
        **overrides,
    })


@pytest.mark.parametrize("overrides", [
    {"metric_id": "salary"}, {"dimensions": ["employee_id"]},
    {"dimensions": ["department", "department"]},
    {"filters": [{"dimension": "leave_type", "value": "annual"}]},
    {"filters": [{"dimension": "department", "value": "x" * 129}]},
    {"filters": [{"dimension": "department", "value": "a"}] * 2},
])
def test_unsupported_arguments_fail_without_exposing_values(overrides: dict) -> None:
    with pytest.raises(UnsupportedMetric) as error:
        validate_report(scope(), spec(**overrides))
    assert "salary" not in str(error.value)
    assert "x" * 129 not in str(error.value)


def test_filter_values_remain_literal_text_and_valid_reports_are_accepted() -> None:
    hostile = "'; DROP SCHEMA reporting CASCADE; --"
    request = spec(metric_id="leave_usage", dimensions=["location"], filters=[
        {"dimension": "leave_type", "value": hostile},
    ])
    assert validate_report(scope(), request).metric_id == "leave_usage"
    assert request.filters[0].value == hostile


@pytest.mark.parametrize("overrides", [
    {"metric_id": "headcount; DROP TABLE x"},
    {"period": None}, {"period": {"start": "2026-12-01", "end": "2026-11-01"}},
    {"tenant_id": "untrusted"},
    {"dimensions": ["department"] * 3},
    {"filters": [{"dimension": "department", "value": "x"}] * 4},
])
def test_malformed_requests_fail_at_boundary(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        spec(**overrides)
