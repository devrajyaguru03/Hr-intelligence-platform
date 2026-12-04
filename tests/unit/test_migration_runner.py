"""Offline validation and safe command failure checks for the migration runner."""

from pathlib import Path
from unittest.mock import Mock

import psycopg
import pytest

from hr_intelligence_platform.backend.adapters.migrations import (
    MAX_MIGRATION_BYTES, MigrationError, apply_migrations, load_migrations, main,
)


def test_load_preserves_exact_bytes_and_order(tmp_path: Path) -> None:
    """Checksums distinguish newline edits and numbered files load in order."""
    (tmp_path / "0002_second.sql").write_bytes(b"SELECT 2;\r\n")
    (tmp_path / "0001_first.sql").write_bytes(b"SELECT 1;\n")
    loaded = load_migrations(tmp_path)
    assert [m.revision for m in loaded] == [1, 2]
    assert loaded[1].source == "SELECT 2;\r\n"
    checksum = loaded[1].checksum
    (tmp_path / "0002_second.sql").write_bytes(b"SELECT 2;\n")
    assert load_migrations(tmp_path)[1].checksum != checksum


@pytest.mark.parametrize("name, content", [
    ("0000_zero.sql", b"SELECT 1;"),
    ("0002_gap.sql", b"SELECT 1;"),
    ("first.sql", b"SELECT 1;"),
    ("0001_bad-name.sql", b"SELECT 1;"),
    ("0001_empty.sql", b" \n"),
    ("0001_invalid.sql", b"\xff"),
    ("0001_nul.sql", b"SELECT\x00 1;"),
    ("0001_large.sql", b" " * (MAX_MIGRATION_BYTES + 1)),
])
def test_reject_invalid_sources(tmp_path: Path, name: str, content: bytes) -> None:
    """Reject invalid deployment artifacts before connecting or executing SQL."""
    (tmp_path / name).write_bytes(content)
    with pytest.raises(MigrationError):
        load_migrations(tmp_path)


def test_reject_symlink_and_duplicate_revision(tmp_path: Path) -> None:
    """Do not follow linked SQL or accept ambiguous revision numbering."""
    source = tmp_path / "source"
    source.write_text("SELECT 1;")
    link = tmp_path / "0001_first.sql"
    link.symlink_to(source)
    with pytest.raises(MigrationError):
        load_migrations(tmp_path)
    link.unlink()
    link.write_text("SELECT 1;")
    (tmp_path / "0001_other.sql").write_text("SELECT 2;")
    with pytest.raises(MigrationError):
        load_migrations(tmp_path)


def test_missing_directory(tmp_path: Path) -> None:
    """An absent migration directory is an error, never a successful no-op."""
    with pytest.raises(MigrationError):
        load_migrations(tmp_path / "missing")


def test_repository_revisions_are_loadable_and_contiguous() -> None:
    """The shipped schema and authorization revisions pass deployment validation offline."""
    root = Path(__file__).resolve().parents[2]
    loaded = load_migrations(root / "migrations")
    assert [(item.revision, item.name) for item in loaded] == [
        (1, "0001_initial_schema.sql"), (2, "0002_authorization.sql"),
        (3, "0003_identity.sql"),
        (4, "0004_readiness.sql"),
        (5, "0005_document_operations.sql"),
        (6, "0006_job_leasing.sql"),
        (7, "0007_ingestion_progress.sql"),
        (8, "0008_publication_retention.sql"),
        (9, "0009_reporting_catalog.sql"),
        (10, "0010_employee_login.sql"),
        (11, "0011_self_service_signup.sql"),
        (12, "0012_signup_account_identifiers.sql"),
    ]


def test_reject_non_dedicated_connection(tmp_path: Path) -> None:
    """Do not nest deployment changes inside an existing caller transaction."""
    (tmp_path / "0001_first.sql").write_text("SELECT 1;")
    conn = Mock(autocommit=False)
    with pytest.raises(MigrationError, match="idle autocommit"):
        apply_migrations(conn, tmp_path)
    conn.execute.assert_not_called()
    conn.autocommit = True
    conn.info.transaction_status = psycopg.pq.TransactionStatus.INTRANS
    with pytest.raises(MigrationError, match="idle autocommit"):
        apply_migrations(conn, tmp_path)
    conn.execute.assert_not_called()


def test_missing_cli_configuration(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """Missing process configuration names the setting without exposing values."""
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    assert main() == 1
    assert capsys.readouterr().err == "Missing database configuration: MIGRATION_DATABASE_URL\n"


@pytest.mark.parametrize("dsn", [
    "host=remote.invalid dbname=synthetic sslmode=disable",
    "host=remote.invalid dbname=synthetic sslmode=require",
    "host=localhost hostaddr=192.0.2.1 dbname=synthetic sslmode=disable",
    "not-valid-conninfo synthetic_sensitive_marker",
])
def test_cli_configuration_errors_are_redacted(
    monkeypatch: pytest.MonkeyPatch, capsys, dsn: str
) -> None:
    """Reject invalid transport/configuration without connecting or echoing secrets."""
    connect = Mock()
    monkeypatch.setenv("MIGRATION_DATABASE_URL", dsn)
    monkeypatch.setattr(psycopg, "connect", connect)
    assert main() == 1
    output = capsys.readouterr()
    assert "Migration command failed" in output.err
    assert "synthetic" not in output.err
    assert not output.out
    connect.assert_not_called()


def test_cli_connection_failure_is_redacted(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """Provider errors cannot echo SQL, personal data or DSN details to operators."""
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "host=localhost dbname=synthetic")
    monkeypatch.setattr(psycopg, "connect", Mock(side_effect=psycopg.OperationalError(
        "synthetic_sensitive_marker"
    )))
    assert main() == 1
    assert "synthetic_sensitive_marker" not in capsys.readouterr().err
