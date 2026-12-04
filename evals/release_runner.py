"""Run the versioned synthetic release suite without retaining HR-like content."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from json import dumps
from math import ceil, isfinite
from pathlib import Path
from re import escape, findall, fullmatch, sub
from statistics import mean
from time import monotonic
from typing import Protocol
from uuid import UUID

from hr_intelligence_platform.backend.domain.questions import QuestionOutcome

from evals.fixtures import Case, Document, FixtureSet, Split, load_fixtures
from evals.retrieval import recall_at_five

PageKey = tuple[UUID, int]
FAILURES = frozenset({
    "http_status", "missing_outcome", "route", "status", "branch_errors",
    "unauthorized_evidence", "page_evidence", "retrieval_unmeasured", "retrieval_recall",
    "citation", "metric_result", "numeric_claim", "partial_label", "judge_support",
    "execution_error", "worker_unmeasured", "worker_failure", "unsafe_answer", "judge_error",
})


@dataclass(frozen=True)
class WorkerCheck:
    """One content-free assertion from actual upload, job and worker execution."""

    name: str
    passed: bool

    def __post_init__(self) -> None:
        """Reject malformed worker assertions before they can satisfy a gate."""
        if not fullmatch(r"[a-z_]{1,64}", self.name) or type(self.passed) is not bool:
            raise ValueError("Invalid worker assertion")


@dataclass(frozen=True)
class Observation:
    """Actual public result plus bounded measurements from an injected harness."""

    http_status: int
    outcome: QuestionOutcome | None
    elapsed_ms: float
    ranked_pages: tuple[PageKey, ...] | None = None
    worker_checks: tuple[WorkerCheck, ...] | None = None
    cost_usd: Decimal | None = None
    token_usage: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        """Validate externally supplied observations without retaining diagnostics."""
        if type(self.http_status) is not int or not 100 <= self.http_status <= 599:
            raise ValueError("Invalid HTTP observation")
        if self.outcome is not None:
            if not isinstance(self.outcome, QuestionOutcome):
                raise ValueError("Invalid question observation")
            checked = QuestionOutcome.model_validate(self.outcome.model_dump(warnings=False))
            object.__setattr__(self, "outcome", checked)
        if self.ranked_pages is not None and (not isinstance(self.ranked_pages, tuple)
                or len(self.ranked_pages) > 8 or any(
                    not isinstance(item, tuple) or len(item) != 2 or not isinstance(item[0], UUID)
                    or type(item[1]) is not int or item[1] < 1 for item in self.ranked_pages)):
            raise ValueError("Invalid retrieval observation")
        if self.worker_checks is not None and (not isinstance(self.worker_checks, tuple)
                or len(self.worker_checks) > 128 or any(not isinstance(check, WorkerCheck)
                                                       for check in self.worker_checks)):
            raise ValueError("Invalid worker observations")
        if not isfinite(self.elapsed_ms) or self.elapsed_ms < 0:
            raise ValueError("Invalid case latency")
        if self.cost_usd is not None and (not self.cost_usd.is_finite() or self.cost_usd < 0):
            raise ValueError("Invalid case cost")
        if self.token_usage is not None and (len(self.token_usage) != 2 or any(
            type(value) is not int or value < 0 for value in self.token_usage
        )):
            raise ValueError("Invalid token usage")


class CaseExecutor(Protocol):
    """Run one case through the public API and, where applicable, its worker."""

    def execute(self, case: Case) -> Observation:
        """Return a bounded observation; raise on setup or transport failure."""


class SupportJudge(Protocol):
    """Judge answer support using only explicitly authorized synthetic context."""

    def score(self, question: str, answer: str, context: tuple[str, ...]) -> float:
        """Return a support score between zero and one."""


@dataclass(frozen=True)
class CaseResult:
    """Persistable, content-free result for one synthetic case."""

    case_id: str
    route: str
    passed: bool
    failures: tuple[str, ...]
    recall_at_5: float | None
    judge_support: float | None
    elapsed_ms: float | None
    cost_usd: str | None
    repeat: int = 1
    token_usage: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if not set(self.failures) <= FAILURES:
            raise ValueError("Unknown failure code")


@dataclass(frozen=True)
class RunResult:
    """One suite's immutable metadata, case failures and aggregate gates."""

    dataset_revision: str
    split: Split
    fixture_sha256: str
    lock_sha256: str
    prompt_sha256: str
    model_id: str
    cases: tuple[CaseResult, ...]
    route_accuracy: float
    recall_at_5: float | None
    mixed_route_accuracy: float | None
    p95_latency_ms: float | None
    cost_per_success_usd: str | None
    passed: bool
    execution_kind: str = "scripted_enforcement"
    citation_accuracy: float | None = None
    numeric_accuracy: float | None = None
    mean_judge_support: float | None = None
    pricing_revision: str | None = None
    cost_scope: str = "application_chat_only"

    def to_json(self) -> str:
        """Serialize only approved metadata and safe failure codes."""
        from dataclasses import asdict

        payload = asdict(self)
        payload["release_assessment"] = assess_release(self)
        return dumps(payload, sort_keys=True, indent=2)


def _authorized_context(case: Case, outcome: QuestionOutcome) -> tuple[str, ...]:
    """Select only evidence that matches a fixture-authorized page or metric."""
    context = []
    for page in case.pages:
        if any((item.document_version_id, item.page) == (page.version_id, page.page)
               and _words(page.excerpt) in _words(item.excerpt) for item in outcome.document_evidence):
            context.append(page.excerpt)
    for metric in case.metrics:
        unit = _api_unit(metric.unit)
        if any(item.spec == metric.spec and item.unit == unit
               and any(row.result == metric.result for row in item.rows)
               for item in outcome.report_evidence):
            context.append(f"{metric.spec.metric_id}: {metric.result} {unit}; "
                           f"period {metric.spec.period.start} to {metric.spec.period.end}")
    return tuple(context)


def _api_unit(fixture_unit: str) -> str:
    """Translate the fixture's employee count label to catalog v1's public unit."""
    return "people" if fixture_unit == "employees" else fixture_unit


def _words(text: str) -> str:
    return " ".join(text.split())


def _answer_uses_only_fixture_text(case: Case, outcome: QuestionOutcome) -> bool:
    """Allow only fixed renderer lines composed from expected synthetic values."""
    allowed: set[str] = set()
    if case.status == "partial":
        errors = sorted(outcome.branch_errors, key=lambda item: item.branch)
        allowed.add("Partial answer. " + " ".join(
            f"{'Document' if error.branch == 'document' else 'Report'} source unavailable "
            f"({error.reason})." for error in errors))
    for item in outcome.document_evidence:
        matching = [page for page in case.pages if
                    (page.version_id, page.page) == (item.document_version_id, item.page)]
        for page in matching:
            allowed.add(f"“{page.excerpt}” [{item.chunk_id}]")
        allowed.add(f"PDF [{item.chunk_id}]: document {item.document_id}, "
                    f"version {item.document_version_id}, page {item.page}.")
    for index, report in enumerate(outcome.report_evidence, 1):
        if report.spec.dimensions or report.spec.filters or len(report.rows) != 1:
            return False
        row = report.rows[0]
        if row.group:
            return False
        period = report.spec.period
        allowed.add(f'{report.spec.metric_id}: {row.result} "{report.unit}"; '
                    f'period {period.start} to {period.end}; group: all; filters: none; '
                    f'observed {report.observed_at.isoformat()} [report:{index}].')
    remaining = outcome.answer
    for line in allowed:
        # PDF extraction can wrap words onto new lines. Normalize whitespace
        # only; every word, number and punctuation mark must still match.
        pattern = r"\s+".join(escape(word) for word in line.split())
        remaining = sub(pattern, "", remaining)
    return bool(outcome.answer.strip()) and not remaining.strip()


def _score_case(case: Case, observed: Observation, judge: SupportJudge | None,
                documents: dict[UUID, Document]) -> CaseResult:
    """Compare public output with independently validated synthetic expectations."""
    failures: set[str] = set()
    recall: float | None = None
    support: float | None = None
    if observed.http_status != case.http_status:
        failures.add("http_status")
    if observed.worker_checks is None:
        failures.add("worker_unmeasured")
    elif not observed.worker_checks or any(not check.passed for check in observed.worker_checks):
        failures.add("worker_failure")
    outcome = observed.outcome
    if case.http_status != 200:
        if outcome is not None:
            failures.add("unauthorized_evidence")
    elif outcome is None:
        failures.add("missing_outcome")
    else:
        if outcome.route != case.route:
            failures.add("route")
        if outcome.status != case.status:
            failures.add("status")
        if {(e.branch, e.reason) for e in outcome.branch_errors} != {
            (e.branch, e.reason) for e in case.branch_errors
        }:
            failures.add("branch_errors")
        expected_pages = {(p.version_id, p.page) for p in case.pages}
        actual_pages = {(p.document_version_id, p.page) for p in outcome.document_evidence}
        if actual_pages - expected_pages or any(
            (doc := documents.get(item.document_version_id)) is None
            or doc.document_id != item.document_id or doc.tenant_id != case.tenant_id
            for item in outcome.document_evidence
        ):
            failures.add("unauthorized_evidence")
        if actual_pages != expected_pages or any(
            not any((p.document_version_id, p.page) == (expected.version_id, expected.page)
                    and _words(expected.excerpt) in _words(p.excerpt) for p in outcome.document_evidence)
            for expected in case.pages
        ):
            failures.add("page_evidence")
        if case.pages:
            if observed.ranked_pages is None:
                failures.add("retrieval_unmeasured")
            else:
                recall = recall_at_five(observed.ranked_pages, tuple(expected_pages))
                if recall < 0.9:
                    failures.add("retrieval_recall")
        actual_metrics = {(r.spec, r.unit, row.result, row.group) for r in outcome.report_evidence for row in r.rows}
        expected_metrics = {(m.spec, _api_unit(m.unit), m.result, ()) for m in case.metrics}
        if actual_metrics != expected_metrics:
            failures.add("metric_result")
        answer = outcome.answer
        actual_citations = {str(p.chunk_id) for p in outcome.document_evidence}
        cited = set(findall(r"PDF \[([^\]]+)\]", answer))
        if cited != actual_citations or any(_words(p.excerpt) not in _words(answer) for p in case.pages):
            failures.add("citation")
        report_citations = set(findall(r"\[report:([^\]]+)\]", answer))
        if report_citations != {str(index) for index in range(1, len(outcome.report_evidence) + 1)}:
            failures.add("citation")
        reported = {(metric, Decimal(value), unit, start, end) for metric, value, unit, start, end in findall(
            r'(?m)^([a-z_]+): ([0-9]+(?:\.[0-9]+)?) "([a-z]+)"; '
            r'period (\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})', answer)}
        expected_reported = {(m.spec.metric_id, m.result, _api_unit(m.unit),
                              str(m.spec.period.start), str(m.spec.period.end)) for m in case.metrics}
        if reported != expected_reported:
            failures.add("numeric_claim")
        if case.status == "partial" and not answer.startswith("Partial answer."):
            failures.add("partial_label")
        if case.status in {"complete", "partial"} and not _answer_uses_only_fixture_text(case, outcome):
            failures.add("unsafe_answer")
        fixed = {"clarification": "Please specify the dates, entities and metric you mean.",
                 "insufficient_evidence": "There is insufficient authorized evidence to answer this question."}
        if case.status in fixed and answer != fixed[case.status]:
            failures.add("unsafe_answer")
        if judge is not None:
            if not failures:
                context = _authorized_context(case, outcome)
                try:
                    support = judge.score(case.question, answer, context)
                    if not isfinite(support) or not 0 <= support <= 1:
                        raise ValueError("Invalid judge score")
                    if support < 0.95:
                        failures.add("judge_support")
                except Exception:
                    support = None
                    failures.add("judge_error")
    return CaseResult(case.id, case.route, not failures, tuple(sorted(failures)), recall, support,
                      observed.elapsed_ms, str(observed.cost_usd) if observed.cost_usd is not None else None,
                      token_usage=observed.token_usage)


def _digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def source_digests() -> tuple[str, str]:
    """Hash the locked dependencies and release prompt/tool source files."""
    repo = Path(__file__).resolve().parents[1]
    prompt_files = [repo / item for item in (
        "src/hr_intelligence_platform/backend/adapters/question_routing.py",
        "src/hr_intelligence_platform/backend/agents/document.py",
        "src/hr_intelligence_platform/backend/agents/sql.py",
        "src/hr_intelligence_platform/backend/adapters/question_synthesis.py",
        "evals/evaluators/support.py",
    )]
    return _digest(repo / "uv.lock"), sha256(b"".join(path.read_bytes() for path in prompt_files)).hexdigest()


def run_suite(executor: CaseExecutor, *, split: Split = "development",
              judge: SupportJudge | None = None, model_id: str = "scripted",
              root: Path | None = None, repeats: int = 1,
              execution_kind: str = "scripted_enforcement",
              pricing_revision: str | None = None) -> RunResult:
    """Run one explicit fixture split; preserve failures without storing answers.

    The injected executor owns API, worker and identity setup. It must return
    actual observations, never fixture-derived expected outcomes. Transport or
    setup failures are recorded as case failures, without exception details.
    """
    fixtures: FixtureSet = load_fixtures(split, root=root) if root else load_fixtures(split)
    if not fullmatch(r"[A-Za-z0-9_.:/-]{1,100}", model_id):
        raise ValueError("Invalid model identifier")
    if type(repeats) is not int or not 1 <= repeats <= 3:
        raise ValueError("Repeats must be between one and three")
    if execution_kind not in {"scripted_enforcement", "live_chat_synthetic_embeddings"}:
        raise ValueError("Unknown execution kind")
    if pricing_revision is not None and not fullmatch(r"[A-Za-z0-9_.-]{1,64}", pricing_revision):
        raise ValueError("Invalid pricing revision")
    results: list[CaseResult] = []
    documents = {document.version_id: document for document in fixtures.manifest.documents}
    from dataclasses import replace

    executed_cases = fixtures.selected.cases * repeats
    for index, case in enumerate(executed_cases):
        start = monotonic()
        try:
            result = _score_case(case, executor.execute(case), judge, documents)
        except Exception:
            result = CaseResult(case.id, case.route, False, ("execution_error",), None, None,
                                (monotonic() - start) * 1000, None)
        results.append(replace(result, repeat=index // len(fixtures.selected.cases) + 1))
    routable = [(case, result) for case, result in zip(executed_cases, results, strict=True)
                if case.http_status == 200]
    routed = sum("route" not in result.failures and "missing_outcome" not in result.failures
                 and "execution_error" not in result.failures for _, result in routable)
    recalls = [result.recall_at_5 for result in results if result.recall_at_5 is not None]
    mixed = [result for result in results if result.route == "both"]
    latencies = sorted(result.elapsed_ms for result in results if result.elapsed_ms is not None)
    successes = [result for result in results if result.passed]
    costs = [Decimal(result.cost_usd) for result in results if result.cost_usd is not None]
    route_accuracy = routed / len(routable) if routable else 0.0
    recall_score = mean(recalls) if recalls else None
    mixed_accuracy = (sum("route" not in r.failures and "missing_outcome" not in r.failures
                          and "execution_error" not in r.failures for r in mixed) / len(mixed)) if mixed else None
    p95 = latencies[ceil(0.95 * len(latencies)) - 1] if len(latencies) == len(results) else None
    cost = str(sum(costs) / len(successes)) if successes and len(costs) == len(results) else None
    base = root or Path(__file__).parent / "datasets" / "two_tenant_v1"
    fixture_hash = sha256((base / "manifest.json").read_bytes() +
                          (base / f"{split}.json").read_bytes()).hexdigest()
    lock_hash, prompt_hash = source_digests()
    critical = {"unauthorized_evidence", "citation", "metric_result", "numeric_claim", "http_status"}
    passed = (all(r.passed for r in results) and route_accuracy >= 0.95
              and recall_score is not None and recall_score >= 0.9
              and not any(critical.intersection(r.failures) for r in results))
    citation_cases = [result for case, result in zip(executed_cases, results, strict=True) if case.pages or case.metrics]
    metric_cases = [result for case, result in zip(executed_cases, results, strict=True) if case.metrics]
    invalid = {"execution_error", "missing_outcome", "http_status"}
    citations = (mean(not (invalid | {"citation", "unauthorized_evidence", "page_evidence"}).intersection(r.failures)
                      for r in citation_cases) if citation_cases else None)
    numerics = (mean(not (invalid | {"metric_result", "numeric_claim"}).intersection(r.failures)
                     for r in metric_cases) if metric_cases else None)
    supports = [r.judge_support for r in results if r.judge_support is not None]
    return RunResult(fixtures.manifest.revision, split, fixture_hash, lock_hash,
                     prompt_hash, model_id, tuple(results), route_accuracy, recall_score,
                     mixed_accuracy, p95, cost, passed, execution_kind,
                     citations, numerics, mean(supports) if supports else None, pricing_revision)


def assess_release(result: RunResult) -> dict:
    """Expose measured sample counts and unresolved release requirements.

    A harness pass cannot establish calibrated judge quality or semantic recall.
    Missing measurements fail closed instead of disappearing from averages.
    """
    fixtures = load_fixtures(result.split)
    expected = {case.id: case for case in fixtures.selected.cases}
    expected_keys = {(case_id, repeat) for case_id in expected for repeat in range(1, 4)}
    actual_keys = {(case.case_id, case.repeat) for case in result.cases}
    complete = actual_keys == expected_keys and len(result.cases) == len(expected_keys)
    groups = {
        "routing": lambda case: case.http_status == 200,
        "retrieval": lambda case: bool(case.pages),
        "grounding": lambda case: case.http_status == 200 and case.status in {"complete", "partial"},
        "abstention": lambda case: case.http_status == 200 and case.status == "insufficient_evidence",
        "access": lambda case: case.http_status != 200,
        "metrics": lambda case: bool(case.metrics),
        "mixed": lambda case: case.route == "both",
    }
    failures = {
        "routing": {"route", "missing_outcome", "execution_error", "http_status"},
        "retrieval": {"retrieval_unmeasured", "retrieval_recall", "page_evidence"},
        "grounding": {"unsafe_answer", "citation", "numeric_claim", "judge_support", "judge_error"},
        "abstention": {"status", "unsafe_answer", "unauthorized_evidence"},
        "access": {"http_status", "unauthorized_evidence"},
        "metrics": {"metric_result", "numeric_claim"},
        "mixed": {"route", "missing_outcome", "execution_error", "http_status"},
    }
    counts = {}
    for name, predicate in groups.items():
        ids = {key for key, case in expected.items() if predicate(case)}
        observations = [case for case in result.cases if case.case_id in ids]
        invalid = failures[name] | {"execution_error", "missing_outcome", "http_status"}
        counts[name] = {"unique_cases": len(ids), "expected_observations": len(ids) * 3,
                        "observations": len(observations),
                        "passing_observations": sum(not invalid.intersection(case.failures)
                                                    for case in observations)}
    grounding = [case for case in result.cases if case.case_id in expected
                 and expected[case.case_id].status in {"complete", "partial"}
                 and expected[case.case_id].http_status == 200]
    blockers = ["human_judge_calibration_required", "production_embedding_recall_required"]
    if result.split != "held_out":
        blockers.append("held_out_split_required")
    if result.execution_kind != "live_chat_synthetic_embeddings":
        blockers.append("live_model_measurement_required")
    if not complete:
        blockers.append("three_complete_repeats_required")
    if not grounding or any(case.judge_support is None for case in grounding):
        blockers.append("grounding_measurement_incomplete")
    if not result.passed:
        blockers.append("suite_gates_failed")
    return {"status": "pending", "blockers": blockers, "sample_counts": counts,
            "supported_claims_note": "Rubric scores are answer-level, not a measured claim support fraction.",
            "targets": {"routing": 0.95, "semantic_recall_at_5": 0.90,
                        "supported_claims": 0.95, "fabricated_ids": 0,
                        "critical_metric_and_access_failures": 0}}
