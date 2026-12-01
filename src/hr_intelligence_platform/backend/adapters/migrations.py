"""Apply trusted repository SQL using an atomic, serialized deployment transaction."""

from dataclasses import dataclass
from hashlib import sha256
from os import environ
from pathlib import Path
import re
import sys

import psycopg
from psycopg import Connection
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus

MIGRATION_LOCK = 814901283471
MAX_MIGRATION_BYTES = 1024 * 1024
MIGRATION_NAME = re.compile(r"([0-9]{4})_[a-z][a-z0-9_]*\.sql\Z")


class MigrationError(RuntimeError):
    """A migration failed validation or execution; diagnostics contain no SQL or DSN."""


@dataclass(frozen=True)
class Migration:
    """One validated repository revision, with its exact source and SHA-256 digest."""

    revision: int
    name: str
    source: str

    @property
    def checksum(self) -> str:
        """Return the checksum of the UTF-8 source, including original newlines."""
        return sha256(self.source.encode("utf-8")).hexdigest()


def load_migrations(directory: Path) -> tuple[Migration, ...]:
    """Load contiguous numbered SQL files; reject missing, empty or unsafe input.

    The directory must be deployment-controlled, never supplied by an API caller.
    Raises MigrationError for invalid names, symlinks, encoding, size or numbering.
    """
    try:
        files = sorted(directory.glob("*.sql"))
        if not directory.is_dir() or not files:
            raise MigrationError("No migration files found")
        migrations = []
        for path in files:
            match = MIGRATION_NAME.fullmatch(path.name)
            if not match or path.is_symlink() or not path.is_file():
                raise MigrationError("Invalid migration file")
            if path.stat().st_size > MAX_MIGRATION_BYTES:
                raise MigrationError("Migration file exceeds size limit")
            source = path.read_bytes().decode("utf-8")
            if not source.strip() or "\x00" in source:
                raise MigrationError("Invalid migration source")
            migrations.append(Migration(int(match[1]), path.name, source))
        if [item.revision for item in migrations] != list(range(1, len(migrations) + 1)):
            raise MigrationError("Migration revisions must be contiguous from 0001")
        return tuple(migrations)
    except (OSError, UnicodeError):
        raise MigrationError("Cannot read migration files") from None


def apply_migrations(conn: Connection, directory: Path) -> tuple[int, ...]:
    """Apply pending trusted SQL and its ledger atomically, returning applied revisions.

    Requires a dedicated idle autocommit connection owned by the deployment caller.
    The transaction-scoped advisory lock serializes bootstrap and ledger reads too.
    Raises MigrationError on drift, invalid input, timeouts or database failure.
    """
    migrations = load_migrations(directory)
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise MigrationError("Migrations require an idle autocommit connection")
    try:
        with conn.transaction():
            conn.execute("SET LOCAL search_path = pg_catalog")
            conn.execute("SET LOCAL lock_timeout = '10s'")
            conn.execute("SET LOCAL statement_timeout = '60s'")
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
            conn.execute("CREATE SCHEMA IF NOT EXISTS migration_control")
            conn.execute("REVOKE ALL ON SCHEMA migration_control FROM PUBLIC")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS migration_control.schema_revisions (
                    revision integer PRIMARY KEY CHECK (revision > 0),
                    name text NOT NULL UNIQUE,
                    checksum text NOT NULL CHECK (checksum ~ '^[0-9a-f]{64}$'),
                    applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
                )
            """)
            conn.execute("REVOKE ALL ON migration_control.schema_revisions FROM PUBLIC")
            applied = conn.execute(
                "SELECT revision, name, checksum FROM migration_control.schema_revisions "
                "ORDER BY revision"
            ).fetchall()
            expected = [(m.revision, m.name, m.checksum) for m in migrations[:len(applied)]]
            if applied != expected:
                raise MigrationError("Migration history differs from repository revisions")
            pending = migrations[len(applied):]
            for migration in pending:
                # SQL is a reviewed deployment artifact, never user/model-supplied input.
                conn.execute(migration.source, prepare=False)
                conn.execute(
                    "INSERT INTO migration_control.schema_revisions "
                    "(revision, name, checksum) VALUES (%s, %s, %s)",
                    (migration.revision, migration.name, migration.checksum),
                )
            return tuple(item.revision for item in pending)
    except psycopg.Error:
        raise MigrationError("Database migration failed; transaction rolled back") from None


def main() -> int:
    """Run deployment migrations from the repository root; return a safe CLI exit code.

    Reads MIGRATION_DATABASE_URL from process secrets only. Remote connections must
    use verify-full TLS. Runtime pools and application identities are not used.
    """
    dsn = environ.get("MIGRATION_DATABASE_URL")
    if not dsn:
        sys.stderr.write("Missing database configuration: MIGRATION_DATABASE_URL\n")
        return 1
    try:
        config = conninfo_to_dict(dsn)
        local_hosts = ("localhost", "127.0.0.1", "::1")
        is_local = config.get("host") in local_hosts and (
            not config.get("hostaddr") or config["hostaddr"] in local_hosts
        )
        if not is_local:
            if config.get("sslmode") != "verify-full":
                raise MigrationError("Remote migrations require verify-full TLS")
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
            revisions = apply_migrations(conn, Path("migrations"))
        sys.stdout.write(f"Migrations applied: {len(revisions)}\n")
        return 0
    except (MigrationError, psycopg.Error):
        sys.stderr.write("Migration command failed; check deployment configuration and revisions\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
