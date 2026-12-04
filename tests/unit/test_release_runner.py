"""DEV-105: deterministic release scores and privacy boundaries."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from evals.fixtures import Case, load_fixtures
from evals.release_runner import Observation, WorkerCheck, run_suite
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, ReportEvidence
from hr_intelligence_platform.backend.domain.metrics import ReportRow
from hr_intelligence_platform.backend.domain.questions import BranchError, QuestionOutcome


class SyntheticExecutor:
    """Return scripted public-shaped observations for scorer tests only."""

    def __init__(self, *, tamper: str | None = None) -> None:
        self.tamper = tamper

    def execute(self, case: Case) -> Observation:
        """Build a known observation; never substitute for an API acceptance run."""
        if case.http_status != 200:
            return Observation(case.http_status, None, 10, worker_checks=(WorkerCheck("worker", True),))
        documents = {d.version_id: d for d in load_fixtures().manifest.documents}
        docs = tuple(DocumentEvidence(document_id=documents[page.version_id].document_id,
                     document_version_id=page.version_id,
                     page=page.page, chunk_id=UUID(int=index + 1), excerpt=page.excerpt)
                     for index, page in enumerate(case.pages))
        reports = tuple(ReportEvidence(spec=metric.spec,
                        unit="people" if metric.unit == "employees" else metric.unit,
                        rows=(ReportRow(result=metric.result),),
                        observed_at=datetime(2026, 8, 1, tzinfo=UTC)) for metric in case.metrics)
        lines = []
        if case.status == "partial":
            lines.append(f"Partial answer. Report source unavailable ({case.branch_errors[0].reason}).")
        for item in docs:
            lines.append(f"“{item.excerpt}” [{item.chunk_id}]")
            lines.append(f"PDF [{item.chunk_id}]: document {item.document_id}, "
                         f"version {item.document_version_id}, page {item.page}.")
        for index, item in enumerate(reports, 1):
            metric = item.spec
            lines.append(f'{metric.metric_id}: {item.rows[0].result} "{item.unit}"; '
                         f'period {metric.period.start} to {metric.period.end}; '
                         f'group: all; filters: none; observed {item.observed_at.isoformat()} '
                         f'[report:{index}].')
        answer = "\n".join(lines) or ("Please specify the dates, entities and metric you mean."
                                      if case.status == "clarification" else
                                      "There is insufficient authorized evidence to answer this question.")
        if self.tamper == case.id:
            answer += '\nheadcount: 999 "employees"; period 2026-06-01 to 2026-06-30'
        outcome = QuestionOutcome(run_id=UUID(int=1), route=case.route, status=case.status,
                                  answer=answer, document_evidence=docs, report_evidence=reports,
                                  branch_errors=tuple(BranchError.model_validate(e.model_dump())
                                                      for e in case.branch_errors))
        ranked = tuple((page.version_id, page.page) for page in case.pages)
        return Observation(200, outcome, 10, ranked_pages=ranked,
                           worker_checks=(WorkerCheck("worker", True),), cost_usd=Decimal("0.01"))


def test_full_development_split_scores_and_redacts() -> None:
    """Run all development answer keys and retain only safe metadata."""
    report = run_suite(SyntheticExecutor())
    assert report.passed and report.route_accuracy == 1
    assert report.recall_at_5 == 1 and report.mixed_route_accuracy == 1
    assert len(report.cases) == 18 and report.p95_latency_ms == 10
    assert report.fixture_sha256 and report.lock_sha256 and report.prompt_sha256
    assert "Employees receive" not in report.to_json()
    assert "How many" not in report.to_json()
    assert "0.01" in report.to_json()


def test_numeric_invention_blocks_gate() -> None:
    """Reject extra numeric report text even when the expected value appears."""
    report = run_suite(SyntheticExecutor(tamper="dev_headcount"))
    assert not report.passed
    assert "numeric_claim" in next(r for r in report.cases if r.case_id == "dev_headcount").failures


def test_missing_retrieval_observation_and_worker_check_fail_closed() -> None:
    """Do not claim measured recall or ingestion when the harness omitted them."""
    class Unmeasured(SyntheticExecutor):
        def execute(self, case: Case) -> Observation:
            observed = super().execute(case)
            return replace(observed, ranked_pages=None, worker_checks=None)

    report = run_suite(Unmeasured())
    assert not report.passed
    assert "retrieval_unmeasured" in report.cases[0].failures
    assert "worker_unmeasured" in report.cases[0].failures


def test_judge_receives_only_expected_authorized_evidence() -> None:
    """Keep unexpected passages out of paid judge input and fail access first."""
    seen = []

    class Judge:
        def score(self, question: str, answer: str, context: tuple[str, ...]) -> float:
            seen.append(context)
            return 1.0

    report = run_suite(SyntheticExecutor(), judge=Judge())
    assert report.passed
    assert seen and all("99 days" not in item for context in seen for item in context)


def test_foreign_document_identity_blocks_judge() -> None:
    """Reject a mismatched document owner even with the expected version/page."""
    calls = []

    class Foreign(SyntheticExecutor):
        def execute(self, case: Case) -> Observation:
            observed = super().execute(case)
            if case.id != "dev_aster_policy" or observed.outcome is None:
                return observed
            item = observed.outcome.document_evidence[0].model_copy(update={"document_id": UUID(int=999)})
            outcome = observed.outcome.model_copy(update={"document_evidence": (item,)})
            return replace(observed, outcome=outcome)

    class Judge:
        def score(self, question: str, answer: str, context: tuple[str, ...]) -> float:
            calls.append(question)
            return 1.0

    report = run_suite(Foreign(), judge=Judge())
    target = next(item for item in report.cases if item.case_id == "dev_aster_policy")
    assert "unauthorized_evidence" in target.failures
    assert target.judge_support is None
    forbidden_question = next(case.question for case in load_fixtures().selected.cases
                              if case.id == "dev_aster_policy")
    assert forbidden_question not in calls


def test_unexpected_answer_text_never_reaches_judge() -> None:
    """Do not send arbitrary answer prose to a paid judge."""
    seen = []

    class Judge:
        def score(self, question: str, answer: str, context: tuple[str, ...]) -> float:
            seen.append(answer)
            return 1.0

    report = run_suite(SyntheticExecutor(tamper="dev_headcount"), judge=Judge())
    target = next(item for item in report.cases if item.case_id == "dev_headcount")
    assert "unsafe_answer" in target.failures
    assert all("999" not in answer for answer in seen)


def test_invalid_model_identifier_rejected() -> None:
    """Exclude untrusted metadata from the persisted experiment record."""
    with pytest.raises(ValueError, match="Invalid model identifier"):
        run_suite(SyntheticExecutor(), model_id="secret\nvalue")


def test_observation_rejects_invalid_measurements() -> None:
    """Reject impossible latency and cost values at the measurement boundary."""
    with pytest.raises(ValueError):
        Observation(200, None, float("nan"))
    with pytest.raises(ValueError):
        Observation(200, None, 1, cost_usd=Decimal("-1"))
    with pytest.raises(ValueError):
        Observation(999, None, 1)
    with pytest.raises(ValueError):
        Observation(200, None, 1, ranked_pages=((UUID(int=1), 0),))
    with pytest.raises(ValueError):
        WorkerCheck("worker", "yes")
    with pytest.raises(ValueError):
        Observation(200, None, 1, token_usage=(-1, 0))


def test_three_repeats_retain_individual_results() -> None:
    """Keep variable runs separate so a failure cannot disappear in an average."""
    report = run_suite(SyntheticExecutor(), repeats=3)
    assert len(report.cases) == 54
    assert {case.repeat for case in report.cases} == {1, 2, 3}
    assert report.execution_kind == "scripted_enforcement"
    assert report.passed


def test_pdf_line_wrapping_does_not_change_evidence_meaning() -> None:
    """Accept extraction whitespace while keeping words, punctuation and numbers exact."""
    class Wrapped(SyntheticExecutor):
        def execute(self, case: Case) -> Observation:
            observed = super().execute(case)
            if observed.outcome is None or not case.pages:
                return observed
            outcome = observed.outcome
            documents = tuple(item.model_copy(update={"excerpt": item.excerpt.replace("annual leave", "annual\nleave")})
                              for item in outcome.document_evidence)
            outcome = outcome.model_copy(update={"document_evidence": documents,
                                                 "answer": outcome.answer.replace("annual leave", "annual\nleave")})
            return replace(observed, outcome=outcome)

    assert run_suite(Wrapped()).passed


def test_judge_outage_preserves_case_measurements_and_safe_failure() -> None:
    """A judge outage must not discard successful API measurements or expose its error."""
    class Unavailable:
        def score(self, question: str, answer: str, context: tuple[str, ...]) -> float:
            raise RuntimeError("private provider detail")

    report = run_suite(SyntheticExecutor(), judge=Unavailable())
    assert not report.passed
    assert report.cases[0].failures == ("judge_error",)
    assert report.cases[0].elapsed_ms == 10
    assert "private provider detail" not in report.to_json()
