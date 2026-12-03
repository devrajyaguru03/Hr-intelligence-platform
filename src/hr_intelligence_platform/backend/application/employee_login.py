"""Employee authentication through small injected storage and password ports."""

from hashlib import sha256
from secrets import token_urlsafe
from typing import Protocol
from uuid import UUID

from .ports import SecurityAudit
from ..domain.employees import EmployeeAccount, EmployeeCredentials
from ..domain.errors import AuthenticationRequired
from ..domain.identity import SecurityEvent


class EmployeeAccounts(Protocol):
    """Read accounts and manage expiring opaque sessions without exposing SQL."""

    def account(self, employee_id: str) -> EmployeeAccount | None:
        """Return an administrator-managed account or None; outage raises ProviderUnavailable."""
        ...

    def issue(self, employee_id: str, token_hash: str) -> None:
        """Persist a one-hour session only for a currently active account and membership."""
        ...

    def revoke(self, token_hash: str) -> None:
        """Immediately remove the matching session; unknown hashes are harmless."""
        ...


class PasswordVerifier(Protocol):
    """Verify passwords with a dummy hash for unknown accounts."""

    def matches(self, password: str, encoded: str | None) -> bool:
        """Verify a bounded password without revealing whether an account exists."""
        ...


class EmployeeLogin:
    """Verify credentials before issuing sessions; fail closed on audit failure."""

    def __init__(self, accounts: EmployeeAccounts, passwords: PasswordVerifier,
                 audit: SecurityAudit) -> None:
        """Inject account storage, password verification and durable redacted audit."""
        self._accounts, self._passwords, self._audit = accounts, passwords, audit

    def login(self, credentials: EmployeeCredentials, correlation_id: UUID) -> str:
        """Return a new private token or raise AuthenticationRequired/ProviderUnavailable."""
        account = self._accounts.account(credentials.employee_id)
        valid = self._passwords.matches(credentials.password,
                                       account.password_hash if account else None)
        allowed = valid and account is not None and account.active
        self._audit.append(SecurityEvent(correlation_id=correlation_id,
            actor_ref=sha256(credentials.employee_id.encode()).hexdigest(),
            action="authentication", outcome="allowed" if allowed else "denied"))
        if not allowed:
            raise AuthenticationRequired()
        token = token_urlsafe(32)
        self._accounts.issue(credentials.employee_id, sha256(token.encode()).hexdigest())
        return token

    def logout(self, token: str) -> None:
        """Revoke a server-held token so API requests immediately lose access."""
        self._accounts.revoke(sha256(token.encode()).hexdigest())

    def record(self, correlation_id: UUID, *, allowed: bool) -> None:
        """Append a metadata-only broker decision; audit outages deny the operation."""
        self._audit.append(SecurityEvent(correlation_id=correlation_id,
            action="authentication", outcome="allowed" if allowed else "denied"))
