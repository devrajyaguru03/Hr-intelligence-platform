"""Identity resolved by the authentication and membership layer."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints

from . import Contract

Capability = Literal["documents:read", "documents:write", "reports:read"]


class TrustedScope(Contract):
    """Verified tenant and principal with explicitly granted capabilities."""

    tenant_id: UUID
    principal_id: UUID
    capabilities: frozenset[Capability] = frozenset()


class VerifiedIdentity(Contract):
    """Issuer and subject extracted only after access-token verification."""

    issuer: Annotated[str, StringConstraints(min_length=1, max_length=2048)] = Field(repr=False)
    subject: Annotated[str, StringConstraints(min_length=1, max_length=255)] = Field(repr=False)


class Membership(Contract):
    """Server-managed scope and current revocation state for a verified identity."""

    scope: TrustedScope
    active: bool


class SecurityEvent(Contract):
    """Allowlisted audit metadata; never contains a token, subject or document text."""

    correlation_id: UUID
    actor_ref: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = None
    scope: TrustedScope | None = None
    action: Literal["authentication", "authorization"]
    outcome: Literal["allowed", "denied", "failed"]
