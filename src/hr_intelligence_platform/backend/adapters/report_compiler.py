"""Compile logical report requests into static approved-view queries."""

from dataclasses import dataclass, field

from ..application.metric_catalog import validate_report
from ..domain.identity import TrustedScope
from ..domain.metrics import MetricDefinition, ReportSpec

MAX_REPORT_ROWS = 100

# All identifiers are source-controlled literals. Grouping flags select exactly
# one CUBE level; values never supply SQL syntax, identifiers, or joins.
_HEADCOUNT = """SELECT period_start,period_end,department,location,
department_total,location_total,result,unit FROM reporting.headcount_v1
WHERE department_total=%s AND location_total=%s
ORDER BY department COLLATE "C" NULLS FIRST,location COLLATE "C" NULLS FIRST
LIMIT 101"""
_LEAVE_USAGE = """SELECT period_start,period_end,department,location,
department_total,location_total,result,unit FROM reporting.leave_usage_v1
WHERE department_total=%s AND location_total=%s
ORDER BY department COLLATE "C" NULLS FIRST,location COLLATE "C" NULLS FIRST
LIMIT 101"""

BIND_REPORT_SETTINGS = """SELECT set_config('reporting.start_date',%s,true),
set_config('reporting.end_date',%s,true),set_config('reporting.department',%s,true),
set_config('reporting.location',%s,true),set_config('reporting.leave_type',%s,true)"""


@dataclass(frozen=True)
class CompiledReport:
    """Internal immutable execution plan with private bound values."""

    spec: ReportSpec = field(repr=False)
    metric: MetricDefinition
    statement: str
    parameters: tuple[int, int]
    settings: tuple[str, str, str, str, str] = field(repr=False)


def compile_report(scope: TrustedScope, spec: ReportSpec) -> CompiledReport:
    """Validate scope/spec and return static SQL plus separate bound values.

    Raise PermissionDenied, UnsupportedMetric, or Pydantic ValidationError before
    database execution. Extra fields (including joins) are forbidden by ReportSpec.
    Revalidate even constructed models so validation cannot be bypassed internally.
    """
    checked = ReportSpec.model_validate(spec.model_dump(warnings=False))
    metric = validate_report(scope, checked)
    filters = {item.dimension: item.value for item in checked.filters}
    statements = {"headcount": _HEADCOUNT, "leave_usage": _LEAVE_USAGE}
    return CompiledReport(
        spec=checked, metric=metric, statement=statements[metric.metric_id],
        parameters=(int("department" not in checked.dimensions),
                    int("location" not in checked.dimensions)),
        settings=(checked.period.start.isoformat(), checked.period.end.isoformat(),
                  filters.get("department", ""), filters.get("location", ""),
                  filters.get("leave_type", "")),
    )
