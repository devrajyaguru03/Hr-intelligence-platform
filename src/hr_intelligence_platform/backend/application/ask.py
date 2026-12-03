"""Question use case: validate, establish a shared budget, and audit permission checks."""

import asyncio
from math import isfinite
from uuid import UUID, uuid4

from .blocking import run_blocking
from .ports import QuestionWorkflow, SecurityAudit
from ..domain.errors import PermissionDenied, ProviderUnavailable
from ..domain.identity import SecurityEvent, TrustedScope
from ..domain.questions import QuestionCommand, QuestionExecution, Route

REQUEST_SECONDS = 30.0


def require_route(scope: TrustedScope, route: Route) -> None:
    """Deny any route whose source capability is absent, without silent downgrades."""
    required = {
        "document": {"documents:read"}, "sql": {"reports:read"},
        "both": {"documents:read", "reports:read"}, "clarify": set(),
    }
    if not required[route] <= scope.capabilities:
        raise PermissionDenied()


class QuestionService:
    """Inject an audited workflow and establish the shared execution budget."""

    def __init__(self, workflow: QuestionWorkflow, *, timeout_seconds: float = REQUEST_SECONDS) -> None:
        """Set a finite positive total execution budget of at most 30 seconds."""
        if not isfinite(timeout_seconds) or not 0 < timeout_seconds <= REQUEST_SECONDS:
            raise ValueError("Question deadline must be within 30 seconds")
        self._workflow, self._timeout = workflow, timeout_seconds

    async def ask(self, scope: TrustedScope, command: QuestionCommand, *,
                  run_id: UUID | None = None) -> QuestionExecution:
        """Execute a validated question under trusted scope; propagate denial/cancellation.

        Raise ValueError for invalid commands/identity, ProviderUnavailable for
        routing/audit failures, and PermissionDenied for unavailable capabilities.
        Authentication and fresh membership resolution precede this service.
        """
        if not isinstance(scope, TrustedScope) or not isinstance(command, QuestionCommand):
            raise ValueError("Verified scope and question command are required")
        scope = TrustedScope.model_validate(scope.model_dump())
        command = QuestionCommand.model_validate(command.model_dump())
        if run_id is not None and not isinstance(run_id, UUID):
            raise ValueError("Invalid question run identity")
        return await self._workflow.run(scope, command, run_id=run_id or uuid4(),
            deadline=asyncio.get_running_loop().time() + self._timeout)


async def authorize_question(audit: SecurityAudit, scope: TrustedScope, route: Route,
                             run_id: UUID) -> None:
    """Audit the source permission decision before any source agent is invoked.

    Fail closed with ProviderUnavailable on audit failure; log no provider error.
    """
    allowed = True
    try:
        require_route(scope, route)
        if not scope.capabilities & {"documents:read", "reports:read"}:
            raise PermissionDenied()
    except PermissionDenied:
        allowed = False
    try:
        await run_blocking(audit.append, SecurityEvent(correlation_id=run_id, scope=scope,
            action="authorization", outcome="allowed" if allowed else "denied"))
    except Exception:
        raise ProviderUnavailable("Question authorization unavailable") from None
    if not allowed:
        raise PermissionDenied()
