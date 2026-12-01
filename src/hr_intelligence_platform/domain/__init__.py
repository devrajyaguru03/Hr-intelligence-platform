"""Validated business values shared by the API and worker."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints


class Contract(BaseModel):
    """Immutable value with validated fields and redacted validation diagnostics."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8192)]
CatalogId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
