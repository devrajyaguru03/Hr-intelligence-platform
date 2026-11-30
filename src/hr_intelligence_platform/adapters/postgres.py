"""Role-specific PostgreSQL pools shared by API and worker composition roots."""

from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from os import environ
from uuid import UUID

from pgvector.psycopg import register_vector
from psycopg import Connection
from psycopg_pool import ConnectionPool


class DatabaseRole(StrEnum):
    APPLICATION = "APP_DATABASE_URL"
    INGESTION = "INGEST_DATABASE_URL"
    RETRIEVAL = "RETRIEVAL_DATABASE_URL"
    REPORTING = "REPORTING_DATABASE_URL"


class PostgresConnector:
    def __init__(self, role: DatabaseRole, *, max_connections: int = 4):
        dsn = environ.get(role.value)
        if not dsn:
            raise ValueError(f"Missing database configuration: {role.value}")
        self.role = role
        uses_vectors = role in (DatabaseRole.INGESTION, DatabaseRole.RETRIEVAL)
        self.pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=max_connections,
            timeout=5,
            open=False,
            kwargs={"autocommit": True, "connect_timeout": 5},
            configure=register_vector if uses_vectors else None,
        )

    @contextmanager
    def transaction(self, tenant_id: UUID, principal_id: UUID) -> Iterator[Connection]:
        """Bind verified request identity for this transaction's RLS policies."""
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
