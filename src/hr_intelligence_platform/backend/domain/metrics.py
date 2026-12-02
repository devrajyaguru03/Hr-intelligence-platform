"""Logical reporting inputs independent of database identifiers."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from . import CatalogId, Contract, Text


class Period(Contract):
    """Inclusive reporting dates in the metric's configured time zone."""

    start: date
    end: date

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        """Return the period or raise ValueError for reversed dates."""
        if self.start > self.end:
            raise ValueError("Reporting period ends before it starts")
        return self


class DimensionValue(Contract):
    """One logical catalog dimension and its bound value."""

    dimension: CatalogId
    value: Text


class ReportSpec(Contract):
    """Request for a catalog metric over a mandatory reporting period."""

    metric_id: CatalogId
    period: Period
    dimensions: Annotated[tuple[CatalogId, ...], Field(max_length=2)] = ()
    filters: Annotated[tuple[DimensionValue, ...], Field(max_length=3)] = ()


class MetricDefinition(Contract):
    """Versioned public semantics; contains no executable SQL or identifiers."""

    metric_id: CatalogId
    catalog_version: Literal["v1"]
    description: Text
    unit: Literal["people", "days"]
    timezone: Literal["Asia/Kolkata"]
    period_rule: Literal["active_at_period_end", "approved_days_in_period"]
    minimum_group_size: Annotated[int, Field(strict=True, ge=5)]
    filter_operator: Literal["eq"] = "eq"
    filter_value_type: Literal["text"] = "text"
    allowed_dimensions: tuple[CatalogId, ...]
    allowed_filters: tuple[CatalogId, ...]


class ReportRow(Contract):
    """Single numeric aggregate and its grouping values."""

    group: tuple[DimensionValue, ...] = ()
    result: Annotated[Decimal, Field(allow_inf_nan=False)]
