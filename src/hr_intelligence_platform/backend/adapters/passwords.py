"""Argon2id hashing using maintained library defaults and bounded stored parameters."""

from secrets import token_urlsafe

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError


class ArgonPasswords:
    """Hash account passwords and perform equivalent work for unknown accounts."""

    def __init__(self) -> None:
        """Create a private dummy hash; no reusable default password exists."""
        self._hasher = PasswordHasher()
        self._dummy = self._hasher.hash(token_urlsafe(32))

    def hash(self, password: str) -> str:
        """Hash a 15–128 character provisioned password; raise ValueError if invalid."""
        if not 15 <= len(password) <= 128:
            raise ValueError("Passwords must contain 15–128 characters")
        return self._hasher.hash(password)

    def matches(self, password: str, encoded: str | None) -> bool:
        """Verify trusted Argon2id parameters; malformed hashes deny access safely."""
        candidate = encoded or self._dummy
        # Only hashes produced by our provisioning command are accepted. Bound
        # database-supplied parameters before invoking a memory-intensive verifier.
        if not candidate.startswith("$argon2id$v=19$m=65536,t=3,p=4$") or len(candidate) > 512:
            candidate = self._dummy
            encoded = None
        try:
            matched = self._hasher.verify(candidate, password)
            return bool(matched and encoded is not None)
        except (InvalidHashError, VerificationError):
            return False
