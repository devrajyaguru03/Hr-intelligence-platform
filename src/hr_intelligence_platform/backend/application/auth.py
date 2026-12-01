"""Authenticate identity and resolve permissions through capability-specific ports."""

from hashlib import sha256
import json
from uuid import UUID

from .ports import IdentityVerifier, MembershipReader, SecurityAudit
from ..domain.errors import AuthenticationRequired, InaccessibleObject, PermissionDenied, ProviderUnavailable
from ..domain.identity import Capability, SecurityEvent, TrustedScope

MAX_TOKEN_BYTES = 16384


class AuthenticationService:
    """Compose verification, fresh membership lookup and durable security auditing."""

    def __init__(self, verifier: IdentityVerifier, memberships: MembershipReader,
                 audit: SecurityAudit) -> None:
        """Inject token verification, current membership and append-only audit ports."""
        self._verifier = verifier
        self._memberships = memberships
        self._audit = audit

    def authenticate(self, token: str | None, correlation_id: UUID) -> TrustedScope:
        """Return current trusted scope; audit and raise safe typed failures on denial."""
        actor_ref = None
        scope = None
        outcome = "denied"
        try:
            if (not token or not token.isascii() or len(token) > MAX_TOKEN_BYTES
                    or any(char.isspace() for char in token)):
                raise AuthenticationRequired()
            identity = self._verifier.verify(token)
            actor_ref = sha256(json.dumps(
                [identity.issuer, identity.subject], separators=(",", ":")
            ).encode()).hexdigest()
            membership = self._memberships.resolve(identity)
            if membership is None:
                raise PermissionDenied()
            scope = membership.scope
            if not membership.active:
                raise PermissionDenied()
            outcome = "allowed"
            return scope
        except ProviderUnavailable:
            outcome = "failed"
            raise
        finally:
            self._audit.append(SecurityEvent(
                correlation_id=correlation_id, actor_ref=actor_ref, scope=scope,
                action="authentication", outcome=outcome,
            ))

    def authorize(self, scope: TrustedScope, capability: Capability,
                  correlation_id: UUID, *, object_access: bool = False) -> None:
        """Check a freshly authenticated scope; hide inaccessible objects with 404."""
        allowed = capability in scope.capabilities
        self._audit.append(SecurityEvent(
            correlation_id=correlation_id, scope=scope, action="authorization",
            outcome="allowed" if allowed else "denied",
        ))
        if not allowed:
            raise InaccessibleObject() if object_access else PermissionDenied()
