"""Readiness probes over the pools required by the current process."""

import psycopg

from .postgres import PostgresConnector
from ..domain.errors import ProviderUnavailable

# Bump with every migration required by this application release.
REQUIRED_SCHEMA_REVISION = 12


class PostgresReadiness:
    """Probe actual connections, not just a pool's cached open/closed flag."""

    def __init__(self, connectors: tuple[PostgresConnector, ...]) -> None:
        """Accept the process's required pools; an empty set is never ready."""
        self._connectors = connectors

    def check(self) -> None:
        """Return if every pool is usable and current, otherwise ProviderUnavailable.

        Each pool acquisition and SQL statement is bounded to five seconds.
        Checks are read-only and never query tenant data or bind a user scope.
        """
        if not self._connectors:
            raise ProviderUnavailable()
        try:
            for connector in self._connectors:
                with connector.pool.connection(timeout=5) as conn, conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    conn.execute("SET LOCAL statement_timeout = '5s'")
                    row = conn.execute(
                        "SELECT app.schema_is_current(%s), EXISTS ("
                        "SELECT 1 FROM pg_catalog.pg_extension e "
                        "JOIN pg_catalog.pg_namespace n ON n.oid=e.extnamespace "
                        "WHERE e.extname='vector' AND n.nspname='public')",
                        (REQUIRED_SCHEMA_REVISION,),
                    ).fetchone()
                    if row != (True, True):
                        raise ProviderUnavailable()
        except psycopg.Error:
            raise ProviderUnavailable() from None
