"""Least-privilege, append-only audit persistence for document operations."""

from uuid import uuid4

import psycopg

from .postgres import DatabaseRole, PostgresConnector
from ..domain.audit import AuditEvent
from ..domain.errors import ProviderUnavailable
from ..domain.identity import TrustedScope


class PostgresAuditWriter:
    """Write safe event metadata using a separate application-role transaction."""

    def __init__(self, connector: PostgresConnector) -> None:
        """Require a write-capable application connector or raise ValueError."""
        if connector.role != DatabaseRole.APPLICATION:
            raise ValueError("Audit storage requires the application database role")
        self._connector = connector

    def append(self, scope: TrustedScope, event: AuditEvent) -> None:
        """Persist a scoped event; raise ProviderUnavailable on database failure.

        The pseudonymous actor is the verified internal principal UUID. No raw
        identity, exception details or document content enters the audit ledger.
        """
        try:
            with self._connector.transaction(scope.tenant_id, scope.principal_id) as conn:
                conn.execute(
                    "INSERT INTO app.audit_events "
                    "(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms,evidence_ids) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (scope.tenant_id, uuid4(), event.correlation_id, scope.principal_id,
                     event.action, event.outcome, event.latency_ms, list(event.evidence_ids)),
                )
        except psycopg.Error:
            raise ProviderUnavailable() from None
