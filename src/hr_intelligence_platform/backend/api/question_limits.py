"""Bounded admission owned by one API lifespan and used on its event loop."""

from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Callable
from uuid import UUID

from ..domain.errors import QuestionOverloaded
from ..domain.identity import TrustedScope

RATE_WINDOW_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class QuestionLimits:
    """Validated process-local concurrency, rolling-minute and memory bounds."""

    per_scope: int = 2
    per_minute: int = 10
    total: int = 16
    max_scopes: int = 10000

    def __post_init__(self) -> None:
        """Reject invalid or excessive bounds with a content-free configuration error."""
        for value, maximum in ((self.per_scope, 1024), (self.per_minute, 10000),
                               (self.total, 1024), (self.max_scopes, 100000)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError("Invalid question admission configuration")

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> "QuestionLimits":
        """Read nonsecret limit settings; raise ValueError without echoing values."""
        fields = {"HR_QUESTION_SCOPE_CONCURRENCY": "per_scope",
                  "HR_QUESTION_REQUESTS_PER_MINUTE": "per_minute",
                  "HR_QUESTION_CONCURRENCY": "total",
                  "HR_QUESTION_MAX_SCOPES": "max_scopes"}
        try:
            return cls(**{field: int(environment[key]) for key, field in fields.items()
                          if key in environment})
        except ValueError:
            raise ValueError("Invalid question admission configuration") from None


@dataclass(slots=True)
class _Usage:
    active: int = 0
    starts: deque[float] = field(default_factory=deque)


class QuestionAdmission:
    """Admit without queuing; retain active slots until cancellation cleanup finishes.

    Calls must run on the owning API event loop. Mutations contain no await, so
    admission is atomic there. Each authenticated tenant/principal has one key.
    Rejections do not add rate timestamps or evict live rate-limit records.
    """

    def __init__(self, limits: QuestionLimits, *, clock: Callable[[], float] = monotonic) -> None:
        """Inject validated limits and a monotonic clock for rolling windows."""
        self._limits, self._clock = limits, clock
        self._scopes: dict[tuple[UUID, UUID], _Usage] = {}
        self._active = 0

    @contextmanager
    def enter(self, scope: TrustedScope) -> Iterator[None]:
        """Reserve a slot or raise QuestionOverloaded; always release on exit."""
        now = self._clock()
        for key, usage in tuple(self._scopes.items()):
            while usage.starts and usage.starts[0] <= now - RATE_WINDOW_SECONDS:
                usage.starts.popleft()
            if not usage.active and not usage.starts:
                del self._scopes[key]
        key = (scope.tenant_id, scope.principal_id)
        usage = self._scopes.get(key)
        if (self._active >= self._limits.total
                or (usage is None and len(self._scopes) >= self._limits.max_scopes)
                or (usage is not None and (usage.active >= self._limits.per_scope
                    or len(usage.starts) >= self._limits.per_minute))):
            raise QuestionOverloaded()
        if usage is None:
            usage = self._scopes[key] = _Usage()
        usage.active += 1
        usage.starts.append(now)
        self._active += 1
        try:
            yield
        finally:
            usage.active -= 1
            self._active -= 1
