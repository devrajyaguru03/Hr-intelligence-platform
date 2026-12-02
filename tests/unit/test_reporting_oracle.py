"""DEV-98 hand-calculated oracle anchors and malformed-result regressions."""

from decimal import Decimal

import pytest

from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from tests.reporting_oracle import expected_rows, ledger
from tests.unit.test_metric_catalog import scope, spec
from tests.unit.test_report_compiler import reader, record


@pytest.mark.parametrize("other,headcount,leave", [
    (False, "16", "25.50"), (True, "20", "37.00"),
])
def test_oracle_matches_hand_calculated_totals(other: bool, headcount: str, leave: str) -> None:
    """Anchor the independent calculation rather than trusting it without checks."""
    facts = ledger(other=other)
    assert expected_rows(*facts, spec()) == {(): Decimal(headcount)}
    assert expected_rows(*facts, spec(metric_id="leave_usage")) == {(): Decimal(leave)}


def test_oracle_counts_distinct_people_and_excludes_ineligible_leave() -> None:
    """Sales has 28 entries but only four people; boundary hires/ends count by day."""
    facts = ledger()
    assert expected_rows(*facts, spec(metric_id="leave_usage", dimensions=["department"])) == {
        ("Engineering",): Decimal("9.75"), ("Operations",): Decimal("8.75"),
    }
    assert expected_rows(*facts, spec(dimensions=["department"])) == {
        ("Engineering",): Decimal(7), ("Operations",): Decimal(5),
    }
    assert expected_rows(*facts, spec(metric_id="leave_usage", filters=[
        {"dimension": "department", "value": "Sales"},
    ])) == {}


@pytest.mark.parametrize("metric", ["headcount", "leave_usage"])
@pytest.mark.parametrize("value", [None, Decimal(0)])
def test_null_or_zero_aggregate_fails_closed(
    metric: str, value: Decimal | None, caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed database values cannot become a misleading zero report."""
    adapter, _, _, audit = reader([record(value=value, unit="people" if metric == "headcount" else "days")])
    with pytest.raises(ProviderUnavailable):
        adapter.run(scope(), spec(metric_id=metric))
    assert audit.append.call_args.args[1].outcome == "failed"
    assert not caplog.text


def test_empty_evidence_keeps_all_reporting_coordinates() -> None:
    """Empty reports retain metric/version/period/unit without inventing numbers."""
    adapter, _, _, _ = reader([])
    payload = adapter.run(scope(), spec()).model_dump(mode="json")
    assert payload["catalog_version"] == "v1"
    assert payload["spec"]["metric_id"] == "headcount"
    assert payload["spec"]["period"] == {"start": "2026-11-01", "end": "2026-11-30"}
    assert payload["unit"] == "people"
    assert payload["rows"] == []
