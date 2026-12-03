"""Validated employee credentials and server-managed account records."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints

from . import Contract

EMPLOYEE_ISSUER = "https://employees.internal"
EmployeeId = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9][A-Z0-9_-]{2,31}$")]
EmployeeRole = Literal["employee", "hr_manager"]


class EmployeeCredentials(Contract):
    """Bounded sign-in input; role and tenant cannot be supplied by the caller."""

    employee_id: EmployeeId = Field(repr=False)
    password: str = Field(min_length=1, max_length=128, repr=False)


class EmployeeAccount(Contract):
    """Administrator-provisioned account; readable passwords are never stored."""

    employee_id: EmployeeId = Field(repr=False)
    name: str = Field(min_length=1, max_length=120, repr=False)
    role: EmployeeRole
    tenant_id: UUID
    principal_id: UUID
    password_hash: str = Field(min_length=1, max_length=512, repr=False)
    active: bool
