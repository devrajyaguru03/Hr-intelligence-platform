"""Exercise the real HTTP contract and injected worker setup for synthetic cases."""

from __future__ import annotations

from time import monotonic
from decimal import Decimal
from typing import Protocol

from hr_intelligence_platform.backend.domain.evidence import PageRef
from hr_intelligence_platform.backend.domain.questions import QuestionCommand
from hr_intelligence_platform.backend.domain.questions import QuestionOutcome
from hr_intelligence_platform.frontend.api_client import ApiClient, ClientError

from evals.fixtures import Case, FixtureSet
from evals.release_runner import Observation, PageKey, WorkerCheck


class SuiteEnvironment(Protocol):
    """Own isolated fixture provisioning, identities and worker execution."""

    def prepare(self, case: Case) -> tuple[WorkerCheck, ...]:
        """Set up the case with synthetic data and run required worker checks."""

    def api(self, case: Case) -> ApiClient:
        """Return a token-bound API client for this case's configured identity."""

    def ranked_pages(self, case: Case) -> tuple[PageKey, ...] | None:
        """Return actual authorized retrieval ranking, or None if unobserved."""

    def page_ref(self, case: Case) -> PageRef:
        """Resolve the fixture's version label to its uploaded runtime version."""

    def normalize(self, outcome: QuestionOutcome) -> QuestionOutcome:
        """Map uploaded version IDs back to stable fixture labels for scoring."""

    def cost_usd(self) -> Decimal | None:
        """Return trusted measured chat cost, or None when usage/pricing is unknown."""

    def token_usage(self) -> tuple[int, int] | None:
        """Return reported chat input/output tokens, or None if incomplete."""


class ApiWorkerExecutor:
    """Call public endpoints after the environment runs its isolated worker setup."""

    def __init__(self, fixtures: FixtureSet, environment: SuiteEnvironment) -> None:
        """Inject a validated fixture and a test-only environment."""
        self._cases = frozenset(case.id for case in fixtures.selected.cases)
        self._environment = environment

    def execute(self, case: Case) -> Observation:
        """Observe a question or protected page read without exposing credentials."""
        if case.id not in self._cases:
            raise ValueError("Case is outside the selected fixture split")
        checks = self._environment.prepare(case)
        api = self._environment.api(case)
        start = monotonic()
        try:
            if case.http_status == 404 and case.target_version_id is not None:
                api.page(self._environment.page_ref(case))
                status, outcome = 200, None
            else:
                outcome = api.ask(QuestionCommand(question=case.question))
                outcome = self._environment.normalize(outcome)
                status = 200
        except ClientError as error:
            status, outcome = error.status, None
        ranking = self._environment.ranked_pages(case) if status == 200 else None
        return Observation(http_status=status, outcome=outcome,
                           elapsed_ms=(monotonic() - start) * 1000,
                           ranked_pages=ranking, worker_checks=checks,
                           cost_usd=self._environment.cost_usd(),
                           token_usage=self._environment.token_usage())
