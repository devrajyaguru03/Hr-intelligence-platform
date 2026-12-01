"""Logical reporting inputs independent of database identifiers."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Self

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
    dimensions: tuple[CatalogId, ...] = ()
    filters: tuple[DimensionValue, ...] = ()


class MetricDefinition(Contract):
    """Public catalog entry describing supported groupings and units."""

    metric_id: CatalogId
    unit: Text
    allowed_dimensions: tuple[CatalogId, ...]
    allowed_filters: tuple[CatalogId, ...]


class ReportRow(Contract):
    """Single numeric aggregate and its grouping values."""

    group: tuple[DimensionValue, ...] = ()
    result: Annotated[Decimal, Field(allow_inf_nan=False)]
