"""Bounded connection-pool lifecycle for process entry points."""

from collections.abc import Iterator
from contextlib import contextmanager

from .postgres import DatabaseRole, PostgresConnector


@contextmanager
def open_connector(role: DatabaseRole) -> Iterator[PostgresConnector]:
    """Open the requested role, yielding its connector and closing even after startup failure."""
    connector = PostgresConnector(role)
    try:
        connector.pool.open(wait=True, timeout=5)
        yield connector
    finally:
        connector.pool.close()
