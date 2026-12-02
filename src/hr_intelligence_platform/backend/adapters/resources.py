"""Bounded connection-pool lifecycle for process entry points."""

from collections.abc import Iterator
from contextlib import contextmanager

from psycopg import Error

from .postgres import DatabaseRole, PostgresConnector, POOL_TIMEOUT_SECONDS


@contextmanager
def open_connector(role: DatabaseRole) -> Iterator[PostgresConnector]:
    """Open the requested role, yielding its connector and closing even after startup failure."""
    connector = PostgresConnector(role)
    try:
        try:
            connector.pool.open(wait=True, timeout=POOL_TIMEOUT_SECONDS)
        except Error:
            raise RuntimeError(f"Database pool startup failed: {role.value}") from None
        yield connector
    finally:
        connector.pool.close()
