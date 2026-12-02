"""Content-free, immutable metadata for tenant-scoped security outcomes."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from . import Contract


class AuditEvent(Contract):
    """An operation outcome without document text, tokens, names or error details.

    Scope is supplied separately by trusted application code, never by the model.
    Invalid actions, negative latency and oversized evidence lists are rejected.
    """

    correlation_id: UUID
    action: Literal["access", "upload", "delete", "denied_access"]
    outcome: Literal["allowed", "denied", "failed"]
    latency_ms: Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]
    evidence_ids: Annotated[tuple[UUID, ...], Field(max_length=108)] = ()
