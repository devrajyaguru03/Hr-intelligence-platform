"""Least-privilege PostgreSQL identity lookup and append-only security audit."""

from collections.abc import Mapping
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import ValidationError

from .postgres import DatabaseRole, PostgresConnector
from ..domain.errors import ProviderUnavailable
from ..domain.identity import Membership, SecurityEvent, TrustedScope, VerifiedIdentity


def validate_identity_database_transport(environment: Mapping[str, str]) -> None:
    """Reject remote identity connections without verify-full TLS before pool startup."""
    dsn = environment.get("APP_DATABASE_URL")
    if not dsn:
        raise ValueError("Missing database configuration: APP_DATABASE_URL")
    try:
        settings = conninfo_to_dict(dsn)
    except psycopg.Error:
        raise ValueError("Invalid identity database configuration") from None
    loopback = ("localhost", "127.0.0.1", "::1")
    hostaddr = settings.get("hostaddr", environment.get("PGHOSTADDR", ""))
    local = (settings.get("host") in loopback and (not hostaddr or hostaddr in loopback)
             and not settings.get("service") and not environment.get("PGSERVICE"))
    if not local and settings.get("sslmode") != "verify-full":
        raise ValueError("Remote identity database connections require verify-full TLS")


class PostgresIdentityStore:
    """Resolve only verified identity bindings and write redacted audit metadata."""

    def __init__(self, connector: PostgresConnector) -> None:
        """Require the application-role connector; no privileged bootstrap login."""
        if connector.role != DatabaseRole.APPLICATION:
            raise ValueError("Identity storage requires the application database role")
        self._connector = connector

    def resolve(self, identity: VerifiedIdentity) -> Membership | None:
        """Read current membership using verified issuer/subject; never cache grants."""
        try:
            with self._connector.pool.connection() as conn, conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SET LOCAL statement_timeout = '5s'")
                conn.execute(
                    "SELECT set_config('app.oidc_issuer', %s, true), "
                    "set_config('app.oidc_subject', %s, true)",
                    (identity.issuer, identity.subject),
                )
                row = conn.execute(
                    "SELECT tenant_id, principal_id, capabilities, revoked_at IS NULL "
                    "FROM app.identity_memberships WHERE issuer=%s AND subject=%s",
                    (identity.issuer, identity.subject),
                ).fetchone()
            if row is None:
                return None
            return Membership(scope=TrustedScope(
                tenant_id=row[0], principal_id=row[1], capabilities=frozenset(row[2]),
            ), active=row[3])
        except (psycopg.Error, ValidationError, TypeError, ValueError):
            raise ProviderUnavailable() from None

    def append(self, event: SecurityEvent) -> None:
        """Append one allowlisted decision; failed persistence fails the request closed."""
        try:
            with self._connector.pool.connection() as conn, conn.transaction():
                conn.execute("SET LOCAL statement_timeout = '5s'")
                scope = event.scope
                conn.execute(
                    "SELECT set_config('app.tenant_id', %s, true), "
                    "set_config('app.principal_id', %s, true)",
                    (str(scope.tenant_id) if scope else "", str(scope.principal_id) if scope else ""),
                )
                conn.execute(
                    "INSERT INTO app.authentication_events "
                    "(event_id, correlation_id, actor_ref, tenant_id, principal_id, action, outcome) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (uuid4(), event.correlation_id, event.actor_ref,
                     scope.tenant_id if scope else None, scope.principal_id if scope else None,
                     event.action, event.outcome),
                )
        except psycopg.Error:
            raise ProviderUnavailable() from None
