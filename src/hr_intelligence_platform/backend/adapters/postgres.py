"""Role-specific PostgreSQL pools shared by API and worker composition roots."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from enum import StrEnum
from os import environ
from uuid import UUID

from pgvector.psycopg import register_vector
from psycopg import Connection, Error
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool


class DatabaseRole(StrEnum):
    """Environment setting for each capability-specific runtime database login."""

    APPLICATION = "APP_DATABASE_URL"
    INGESTION = "INGEST_DATABASE_URL"
    RETRIEVAL = "RETRIEVAL_DATABASE_URL"
    REPORTING = "REPORTING_DATABASE_URL"


DEFAULT_MAX_CONNECTIONS = 4
POOL_TIMEOUT_SECONDS = 5


def validate_database_transport(role: DatabaseRole, environment: Mapping[str, str]) -> None:
    """Validate role configuration without exposing DSNs; raise ValueError if unsafe.

    Only explicit loopback connections may omit certificate-verified TLS. Service
    files and inherited address overrides cannot grant the local exception.
    """
    dsn = environment.get(role.value)
    if not dsn:
        raise ValueError(f"Missing database configuration: {role.value}")
    try:
        settings = conninfo_to_dict(dsn)
    except Error:
        raise ValueError(f"Invalid database configuration: {role.value}") from None
    loopback = ("localhost", "127.0.0.1", "::1")
    hostaddr = settings.get("hostaddr", environment.get("PGHOSTADDR", ""))
    local = (settings.get("host") in loopback and (not hostaddr or hostaddr in loopback)
             and not settings.get("service") and not environment.get("PGSERVICE"))
    if not local and settings.get("sslmode") != "verify-full":
        raise ValueError(f"Remote database connections require verify-full TLS: {role.value}")
    # GSS encryption takes precedence over TLS in libpq. Require TLS itself for
    # remote connections so the configured certificate verification is effective.
    if not local and settings.get("gssencmode", "disable") != "disable":
        raise ValueError(f"Remote database connections require gssencmode=disable: {role.value}")


class PostgresConnector:
    """Own a lazy, bounded pool for one least-privilege database role."""

    def __init__(self, role: DatabaseRole, *, max_connections: int = DEFAULT_MAX_CONNECTIONS) -> None:
        """Validate configuration and pool size; raise ValueError before opening sockets."""
        validate_database_transport(role, environ)
        if type(max_connections) is not int or not 1 <= max_connections <= 100:
            raise ValueError("Database pool size must be an integer between 1 and 100")
        dsn = environ[role.value]
        self.role = role
        uses_vectors = role in (DatabaseRole.INGESTION, DatabaseRole.RETRIEVAL)
        self.pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=max_connections,
            timeout=POOL_TIMEOUT_SECONDS,
            max_waiting=max_connections,
            open=False,
            kwargs={"autocommit": True, "connect_timeout": POOL_TIMEOUT_SECONDS, "gssencmode": "disable"},
            configure=register_vector if uses_vectors else None,
        )

    @contextmanager
    def claim_transaction(self) -> Iterator[Connection]:
        """Yield an unscoped transaction for ingestion-only claim/retention routines.

        Raises ValueError for other roles. Statement and pool waits remain bounded;
        transaction-local scope established by the routine clears on exit.
        """
        if self.role != DatabaseRole.INGESTION:
            raise ValueError("Job claims require the ingestion database role")
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("SET LOCAL statement_timeout = '5s'")
            conn.execute("SELECT set_config('app.tenant_id','',true), "
                         "set_config('app.principal_id','',true), "
                         "set_config('app.lease_token','',true)")
            yield conn

    @contextmanager
    def transaction(self, tenant_id: UUID, principal_id: UUID) -> Iterator[Connection]:
        """Yield a scoped connection, resetting identity on commit or rollback.

        Accept verified tenant/principal UUIDs; raise ValueError for invalid scope.
        Pool and database errors propagate to the calling adapter for safe mapping.
        """
        if not isinstance(tenant_id, UUID) or not isinstance(principal_id, UUID):
            raise ValueError("Transaction scope requires tenant and principal UUIDs")
        with self.pool.connection() as conn, conn.transaction():
            if self.role in (DatabaseRole.RETRIEVAL, DatabaseRole.REPORTING):
                conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = '5s'")
            conn.execute(
                "SELECT set_config('app.tenant_id', %s, true), "
                "set_config('app.principal_id', %s, true)",
                (str(tenant_id), str(principal_id)),
            )
            yield conn
