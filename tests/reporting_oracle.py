"""DEV-98 independent synthetic ledger; no production compiler or SQL imports."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from hr_intelligence_platform.backend.domain.metrics import ReportSpec


@dataclass(frozen=True)
class Employee:
    """Synthetic employment interval; ended is the first day not employed."""

    key: int
    hired: date
    ended: date | None
    department: str
    location: str


@dataclass(frozen=True)
class Leave:
    """One synthetic daily allocation, including intentionally ineligible facts."""

    employee: int
    day: date
    amount: Decimal
    kind: str = "annual"
    status: str = "approved"


def ledger(*, other: bool = False) -> tuple[tuple[Employee, ...], tuple[Leave, ...]]:
    """Return distinct tenant ledgers with boundary dates and exact fractions."""
    employees = []
    leave = []
    for index in range(1, 15 if not other else 19):
        department, location = (("Engineering", "Pune") if index <= 5 else
                                ("Operations", "Delhi") if index <= 10 else ("Sales", "Pune"))
        employees.append(Employee(index, date(2026, 1, 1), None, department, location))
        for day, amount, kind, status in [
            (date(2026, 10, 31), "0.75", "annual", "approved"),
            (date(2026, 11, 1), "0.25", "annual", "approved"),
            (date(2026, 11, 15), "0.50" if not other else "0.75", "sick", "approved"),
            (date(2026, 11, 30), "1.00", "annual", "approved"),
            (date(2026, 12, 1), "0.25", "annual", "approved"),
            (date(2026, 11, 12), "1.00", "annual", "rejected"),
            (date(2026, 11, 13), "1.00", "annual", "cancelled"),
        ]:
            leave.append(Leave(index, day, Decimal(amount), kind, status))
    for key, hired, ended in [
        (101, date(2026, 11, 30), None),
        (102, date(2026, 12, 1), None),
        (103, date(2026, 1, 1), date(2026, 11, 30)),
        (104, date(2026, 1, 1), date(2026, 12, 1)),
    ]:
        employees.append(Employee(key, hired, ended, "Engineering", "Pune"))
        # Includes leave before hire and on/after employment end: excluded by rules.
        for day in (date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1)):
            leave.append(Leave(key, day, Decimal("0.25")))
    return tuple(employees), tuple(leave)


def expected_rows(employees: tuple[Employee, ...], leave: tuple[Leave, ...],
                  spec: ReportSpec) -> dict[tuple[str, ...], Decimal]:
    """Calculate publishable totals in Python with a five-distinct-person gate.

    Inputs are synthetic facts and a validated spec. Return grouping tuples and
    exact Decimal totals. Raise ValueError for unsupported fixture metrics.
    """
    if spec.metric_id not in {"headcount", "leave_usage"}:
        raise ValueError("Unsupported oracle metric")
    people = {employee.key: employee for employee in employees}
    contributions = []
    if spec.metric_id == "headcount":
        for employee in employees:
            if employee.hired <= spec.period.end and (employee.ended is None or employee.ended > spec.period.end):
                contributions.append((employee, None, Decimal(1)))
    else:
        for item in leave:
            employee = people[item.employee]
            if (item.status == "approved" and spec.period.start <= item.day <= spec.period.end
                    and employee.hired <= item.day and (employee.ended is None or item.day < employee.ended)):
                contributions.append((employee, item.kind, item.amount))
    totals: dict[tuple[str, ...], Decimal] = {}
    contributors: dict[tuple[str, ...], set[int]] = {}
    for employee, kind, amount in contributions:
        labels = {"department": employee.department, "location": employee.location, "leave_type": kind}
        if any(labels[f.dimension] != f.value for f in spec.filters):
            continue
        group = tuple(labels[name] for name in spec.dimensions)
        totals[group] = totals.get(group, Decimal(0)) + amount
        contributors.setdefault(group, set()).add(employee.key)
    return {group: value for group, value in totals.items() if len(contributors[group]) >= 5}
