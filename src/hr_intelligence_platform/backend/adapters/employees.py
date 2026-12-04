"""Least-privilege employee account and opaque-session storage."""

from hashlib import sha256
from uuid import UUID

from ..domain.signup import Signup

import psycopg
from pydantic import ValidationError

from .postgres import DatabaseRole, PostgresConnector
from ..domain.employees import EMPLOYEE_ISSUER, EmployeeAccount
from ..domain.errors import AuthenticationRequired, ProviderUnavailable
from ..domain.identity import VerifiedIdentity


class PostgresEmployees:
    """Look up one account/session at a time under forced RLS."""

    def __init__(self, connector: PostgresConnector) -> None:
        """Require the application login; never accept an administrative pool."""
        if connector.role != DatabaseRole.APPLICATION:
            raise ValueError("Employee storage requires the application role")
        self._connector = connector

    def register(self, profile: Signup, password_hash: str, correlation_id: UUID) -> str:
        """Atomically create an isolated account; duplicates return a generic denial."""
        try:
            with self._connector.pool.connection() as conn, conn.transaction():
                conn.execute("SET LOCAL statement_timeout = '5s'")
                row = conn.execute(
                    "SELECT app.register_account(%s,%s,%s,%s,%s,%s)",
                    (profile.email, profile.name, profile.company, profile.job_role,
                     password_hash, correlation_id),
                ).fetchone()
                return row[0]
        except psycopg.errors.UniqueViolation:
            raise AuthenticationRequired() from None
        except psycopg.Error:
            raise ProviderUnavailable() from None

    def login_id(self, email: str) -> str | None:
        """Resolve one normalized email under RLS without exposing profile details."""
        try:
            with self._connector.pool.connection() as conn, conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SET LOCAL statement_timeout = '5s'")
                conn.execute("SELECT set_config('app.login_email',%s,true)", (email,))
                row = conn.execute("SELECT employee_id FROM app.signup_profiles WHERE email=%s",
                                   (email,)).fetchone()
                return row[0] if row else None
        except psycopg.Error:
            raise ProviderUnavailable() from None

    def account(self, employee_id: str) -> EmployeeAccount | None:
        """Read one bounded account; database or invalid stored data raises ProviderUnavailable."""
        try:
            with self._connector.pool.connection() as conn, conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SET LOCAL statement_timeout = '5s'")
                conn.execute("SELECT set_config('app.employee_id',%s,true)", (employee_id,))
                row = conn.execute("SELECT employee_id,name,role,tenant_id,principal_id,password_hash,active "
                                   "FROM app.employee_accounts WHERE employee_id=%s", (employee_id,)).fetchone()
            return None if row is None else EmployeeAccount(**dict(zip(
                ("employee_id", "name", "role", "tenant_id", "principal_id", "password_hash", "active"), row)))
        except (psycopg.Error, ValidationError, TypeError, ValueError):
            raise ProviderUnavailable() from None

    def issue(self, employee_id: str, token_hash: str) -> None:
        """Insert a database-timed session; RLS rechecks account and membership revocation."""
        try:
            with self._connector.pool.connection() as conn, conn.transaction():
                conn.execute("SET LOCAL statement_timeout = '5s'")
                conn.execute("SELECT set_config('app.employee_id',%s,true), "
                             "set_config('app.oidc_issuer',%s,true), "
                             "set_config('app.oidc_subject',%s,true)",
                             (employee_id, EMPLOYEE_ISSUER, employee_id))
                conn.execute("INSERT INTO app.employee_sessions(token_hash,employee_id) VALUES (%s,%s)",
                             (token_hash, employee_id))
        except psycopg.errors.InsufficientPrivilege:
            raise AuthenticationRequired() from None
        except psycopg.Error:
            raise ProviderUnavailable() from None

    def verify(self, token: str) -> VerifiedIdentity:
        """Verify an unexpired opaque token and active account; deny malformed or revoked tokens."""
        if len(token) != 43 or not token.isascii() or any(
                c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in token):
            raise AuthenticationRequired()
        digest = sha256(token.encode()).hexdigest()
        try:
            with self._connector.pool.connection() as conn, conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SET LOCAL statement_timeout = '5s'")
                conn.execute("SELECT set_config('app.session_hash',%s,true)", (digest,))
                row = conn.execute("SELECT employee_id FROM app.employee_sessions "
                                   "WHERE token_hash=%s AND expires_at>clock_timestamp()", (digest,)).fetchone()
                if row is None:
                    raise AuthenticationRequired()
                conn.execute("SELECT set_config('app.employee_id',%s,true)", (row[0],))
                active = conn.execute("SELECT active FROM app.employee_accounts WHERE employee_id=%s",
                                      (row[0],)).fetchone()
                if active != (True,):
                    raise AuthenticationRequired()
            return VerifiedIdentity(issuer=EMPLOYEE_ISSUER, subject=row[0])
        except (psycopg.Error, ValidationError, TypeError, ValueError):
            raise ProviderUnavailable() from None

    def revoke(self, token_hash: str) -> None:
        """Delete only the supplied session hash, with transaction-local scope cleanup."""
        try:
            with self._connector.pool.connection() as conn, conn.transaction():
                conn.execute("SET LOCAL statement_timeout = '5s'")
                conn.execute("SELECT set_config('app.session_hash',%s,true)", (token_hash,))
                conn.execute("DELETE FROM app.employee_sessions WHERE token_hash=%s", (token_hash,))
        except psycopg.Error:
            raise ProviderUnavailable() from None
