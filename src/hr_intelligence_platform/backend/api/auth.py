"""FastAPI dependencies for current identity and capability checks."""

from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request

from ..application.auth import AuthenticationService
from ..domain.errors import ProviderUnavailable
from ..domain.identity import Capability, TrustedScope


def authentication_service(request: Request) -> AuthenticationService:
    """Return the injected service or fail closed when identity is not configured."""
    service = getattr(request.app.state, "authentication", None)
    if service is None:
        raise ProviderUnavailable()
    return service


def request_scope(request: Request, service: Annotated[
    AuthenticationService, Depends(authentication_service)
]) -> TrustedScope:
    """Validate one Bearer header and resolve membership afresh for this request."""
    headers = request.headers.getlist("authorization")
    token = None
    if len(headers) == 1:
        scheme, separator, value = headers[0].partition(" ")
        if separator and scheme.lower() == "bearer":
            token = value
    return service.authenticate(token, request.state.correlation_id)


def require_capability(capability: Capability, *, object_access: bool = False
                       ) -> Callable[..., TrustedScope]:
    """Build a checked dependency; object operations conceal denied IDs with 404."""
    if capability not in ("documents:read", "documents:write", "reports:read"):
        raise ValueError("Unknown capability")

    def checked_scope(request: Request,
                      scope: Annotated[TrustedScope, Depends(request_scope)],
                      service: Annotated[AuthenticationService, Depends(authentication_service)],
                      ) -> TrustedScope:
        """Return verified scope only after recording and passing the capability check."""
        correlation_id: UUID = request.state.correlation_id
        service.authorize(scope, capability, correlation_id, object_access=object_access)
        return scope

    return checked_scope
