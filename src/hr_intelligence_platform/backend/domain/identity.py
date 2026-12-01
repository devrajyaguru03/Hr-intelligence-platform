"""Identity resolved by the authentication and membership layer."""

from typing import Literal
from uuid import UUID

from . import Contract

Capability = Literal["documents:read", "documents:write", "reports:read"]


class TrustedScope(Contract):
    """Verified tenant and principal with explicitly granted capabilities."""

    tenant_id: UUID
    principal_id: UUID
    capabilities: frozenset[Capability] = frozenset()
