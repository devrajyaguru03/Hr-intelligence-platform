"""Isolated PostgreSQL databases for explicitly enabled migration/security tests."""

import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

ROOT = Path(__file__).resolve().parents[2]


class PrivateDsn(str):
    """Keep generated test connection settings out of pytest fixture diagnostics."""

    def __repr__(self) -> str:
        """Return a constant marker instead of connection configuration."""
        return "<private test connection>"


@pytest.fixture
def database() -> Iterator[tuple[psycopg.Connection, PrivateDsn]]:
    """Create and remove only a randomly named test database on an approved server.

    Requires an isolated administrative server, never an application database.
    Roles are cluster-scoped and remain available for subsequent test databases.
    """
    if os.getenv("HR_RUN_MIGRATION_TESTS") != "1":
        pytest.skip("Set HR_RUN_MIGRATION_TESTS=1 on an isolated PostgreSQL test server")
    dsn = os.getenv("MIGRATION_TEST_DATABASE_URL")
    if not dsn:
        pytest.fail("Missing MIGRATION_TEST_DATABASE_URL", pytrace=False)
    name = "hr_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        test_dsn = PrivateDsn(make_conninfo(dsn, dbname=name))
        try:
            with psycopg.connect(test_dsn, autocommit=True, connect_timeout=5) as conn:
                conn.execute("CREATE EXTENSION vector WITH SCHEMA public")
                conn.execute((ROOT / "docker/postgres/provision-roles.sql").read_text())
                # Utility DDL cannot bind identifiers; only this fixture's generated
                # database name is composed with psycopg's identifier quoting.
                conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(
                    sql.Identifier(name)))
                conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO hr_migrator, "
                                    "hr_app, hr_ingest, hr_retrieval, hr_reporting").format(
                                        sql.Identifier(name)))
                conn.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO hr_migrator").format(
                    sql.Identifier(name)))
                yield conn, test_dsn
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
