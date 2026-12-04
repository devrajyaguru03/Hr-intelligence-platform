"""Fail-closed promotion checks for sanitized synthetic release reports."""

from __future__ import annotations

from argparse import ArgumentParser
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from json import dumps, loads
from math import isfinite
from os import O_CREAT, O_EXCL, O_WRONLY, fdopen, open as open_fd
from pathlib import Path
from re import fullmatch

from evals.fixtures import load_fixtures
from evals.release_runner import source_digests

MAX_REPORT_BYTES = 1_000_000
CRITICAL_FAILURES = frozenset({
    "unauthorized_evidence", "citation", "metric_result", "numeric_claim",
    "http_status", "page_evidence", "unsafe_answer",
})
REQUIRED_REVIEWS = ("calibration", "semantic_recall", "claim_support")
FAILURE_MESSAGES = {
    "baseline_dataset_mismatch": "Candidate and accepted baseline use different fixtures.",
    "baseline_limits_missing": "Accepted pilot latency or cost limit is missing.",
    "candidate_artifact_mismatch": "Report does not match the candidate wheel.",
    "candidate_revision_mismatch": "Report does not match this lockfile or prompt source.",
    "case_failure": "At least one fixed case failed.",
    "case_results_missing": "Fixed case results are missing.",
    "case_route_mismatch": "A case route does not match the fixed answer key.",
    "citation_failure": "A citation check failed.",
    "cost_regression": "Chat cost exceeds the accepted pilot limit.",
    "cost_unmeasured": "Chat cost was not fully measured.",
    "critical_case_failure": "An access, citation, or critical metric case failed.",
    "duplicate_case_result": "A case repeat was recorded more than once.",
    "external_reviews_missing": "The accepted record lacks required review references.",
    "fixture_revision_mismatch": "Report does not match the checked-in fixture.",
    "grounding_measurement_incomplete": "A factual answer lacks a passing judge measurement.",
    "incomplete_release_assessment": "The release assessment is incomplete.",
    "invalid_accepted_baseline": "Accepted baseline metadata is invalid.",
    "invalid_case_result": "A case result is malformed.",
    "latency_regression": "Response latency exceeds the accepted pilot limit.",
    "latency_unmeasured": "Response latency was not fully measured.",
    "live_held_out_suite_required": "A live held-out suite is required.",
    "measurement_missing": "A required aggregate measurement is missing.",
    "model_revision_missing": "Model revision is missing or invalid.",
    "numeric_failure": "A critical numeric check failed.",
    "retrieval_below_target": "Retrieval recall is below the release target.",
    "retrieval_measurement_incomplete": "A retrieval case lacks a passing recall measurement.",
    "revision_metadata_missing": "Fixture, lockfile, or prompt hash is missing.",
    "routing_below_target": "Routing accuracy is below the release target.",
    "suite_gate_failed": "The release suite reported failed gates.",
    "three_repeats_required": "All fixed cases need three unique repeats.",
}


@dataclass(frozen=True)
class PromotionDecision:
    """Content-free reasons that a candidate can or cannot be promoted."""

    passed: bool
    failures: tuple[str, ...]

    def to_json(self) -> str:
        """Return stable, content-free output for CI and operators."""
        return dumps({"passed": self.passed,
                      "failures": [{"code": code, "message": FAILURE_MESSAGES[code]}
                                   for code in self.failures]}, sort_keys=True)


def _read_json(path: Path) -> dict:
    if not path.is_file() or path.is_symlink():
        raise ValueError("A regular report file is required")
    with path.open("rb") as stream:
        content = stream.read(MAX_REPORT_BYTES + 1)
    if len(content) > MAX_REPORT_BYTES:
        raise ValueError("Report exceeds size limit")
    try:
        value = loads(content)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("Invalid report JSON") from error
    if not isinstance(value, dict):
        raise ValueError("Invalid report structure")
    return value


def _digest(value: object) -> bool:
    return isinstance(value, str) and fullmatch(r"[0-9a-f]{64}", value) is not None


def _nonnegative_number(value: object) -> bool:
    if type(value) is int:
        return value >= 0
    return type(value) is float and isfinite(value) and value >= 0


def _decimal(value: object) -> Decimal | None:
    if not isinstance(value, str):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def _report_failures(report: dict, artifact_digest: str) -> set[str]:
    failures: set[str] = set()
    fixtures = load_fixtures("held_out")
    fixture_root = Path(__file__).parent / "datasets" / "two_tenant_v1"
    expected_fixture_hash = sha256((fixture_root / "manifest.json").read_bytes() +
                                  (fixture_root / "held_out.json").read_bytes()).hexdigest()
    if report.get("dataset_revision") != fixtures.manifest.revision or report.get("fixture_sha256") != expected_fixture_hash:
        failures.add("fixture_revision_mismatch")
    if report.get("artifact_sha256") != artifact_digest:
        failures.add("candidate_artifact_mismatch")
    if report.get("split") != "held_out" or report.get("execution_kind") != "live_chat_synthetic_embeddings":
        failures.add("live_held_out_suite_required")
    if not all(_digest(report.get(field)) for field in ("fixture_sha256", "lock_sha256", "prompt_sha256")):
        failures.add("revision_metadata_missing")
    lock_hash, prompt_hash = source_digests()
    if report.get("lock_sha256") != lock_hash or report.get("prompt_sha256") != prompt_hash:
        failures.add("candidate_revision_mismatch")
    if not isinstance(report.get("model_id"), str) or not fullmatch(r"[A-Za-z0-9_.:/-]{1,100}", report["model_id"]):
        failures.add("model_revision_missing")
    cases = report.get("cases")
    if not isinstance(cases, list) or not cases:
        return failures | {"case_results_missing"}
    keys: set[tuple[str, int]] = set()
    case_ids: set[str] = set()
    expected_cases = {case.id: case for case in fixtures.selected.cases}
    for case in cases:
        if not isinstance(case, dict):
            failures.add("invalid_case_result")
            continue
        case_id, repeat, codes = case.get("case_id"), case.get("repeat"), case.get("failures")
        if not isinstance(case_id, str) or not fullmatch(r"[a-z][a-z0-9_]{0,63}", case_id) or type(repeat) is not int or repeat not in (1, 2, 3):
            failures.add("invalid_case_result")
            continue
        if (case_id, repeat) in keys:
            failures.add("duplicate_case_result")
        keys.add((case_id, repeat))
        case_ids.add(case_id)
        if not isinstance(codes, list) or any(not isinstance(code, str) for code in codes):
            failures.add("invalid_case_result")
            continue
        if CRITICAL_FAILURES.intersection(codes):
            failures.add("critical_case_failure")
        if codes or case.get("passed") is not True:
            failures.add("case_failure")
        if not _nonnegative_number(case.get("elapsed_ms")):
            failures.add("latency_unmeasured")
        if _decimal(case.get("cost_usd")) is None:
            failures.add("cost_unmeasured")
        expected = expected_cases.get(case_id)
        if expected is not None:
            if case.get("route") != expected.route:
                failures.add("case_route_mismatch")
            if expected.http_status == 200 and expected.status in {"complete", "partial"}:
                support = case.get("judge_support")
                if not _nonnegative_number(support) or support < 0.95 or support > 1:
                    failures.add("grounding_measurement_incomplete")
            if expected.pages:
                recall = case.get("recall_at_5")
                if not _nonnegative_number(recall) or recall < 0.9 or recall > 1:
                    failures.add("retrieval_measurement_incomplete")
    expected_ids = set(expected_cases)
    if case_ids != expected_ids or keys != {(case_id, repeat) for case_id in expected_ids for repeat in (1, 2, 3)} or len(cases) != len(expected_ids) * 3:
        failures.add("three_repeats_required")
    assessment = report.get("release_assessment")
    if not isinstance(assessment, dict) or not isinstance(assessment.get("blockers"), list) or "three_complete_repeats_required" in assessment["blockers"]:
        failures.add("incomplete_release_assessment")
    if report.get("passed") is not True:
        failures.add("suite_gate_failed")
    for field in ("route_accuracy", "recall_at_5", "citation_accuracy", "numeric_accuracy", "mean_judge_support"):
        if not _nonnegative_number(report.get(field)):
            failures.add("measurement_missing")
    if _nonnegative_number(report.get("route_accuracy")) and report["route_accuracy"] < 0.95:
        failures.add("routing_below_target")
    if _nonnegative_number(report.get("recall_at_5")) and report["recall_at_5"] < 0.9:
        failures.add("retrieval_below_target")
    if _nonnegative_number(report.get("citation_accuracy")) and report["citation_accuracy"] < 1:
        failures.add("citation_failure")
    if _nonnegative_number(report.get("numeric_accuracy")) and report["numeric_accuracy"] < 1:
        failures.add("numeric_failure")
    if not _nonnegative_number(report.get("p95_latency_ms")):
        failures.add("latency_unmeasured")
    if _decimal(report.get("cost_per_success_usd")) is None:
        failures.add("cost_unmeasured")
    return failures


def _artifact_sha256(path: Path) -> str:
    if not path.is_file() or path.is_symlink() or path.suffix != ".whl":
        raise ValueError("A regular candidate wheel is required")
    return sha256(path.read_bytes()).hexdigest()


def record_acceptance(report_path: Path, artifact: Path, *, reviews: dict[str, str],
                      latency_limit_ms: float, cost_limit_usd: Decimal) -> dict:
    """Prepare an accepted revision record after explicit human review.

    Raise ValueError when the report is incomplete or a review reference is absent.
    The caller must publish this record through the normal reviewed release process.
    """
    report = _read_json(report_path)
    failures = _report_failures(report, _artifact_sha256(artifact))
    if failures:
        raise ValueError("Release report has blocking failures")
    if set(reviews) != set(REQUIRED_REVIEWS) or any(
        not isinstance(value, str) or not fullmatch(r"[A-Za-z0-9_.:/-]{1,100}", value)
        for value in reviews.values()
    ):
        raise ValueError("All external review references are required")
    if not _nonnegative_number(latency_limit_ms) or not cost_limit_usd.is_finite() or cost_limit_usd < 0:
        raise ValueError("Invalid pilot limits")
    reported_cost = _decimal(report["cost_per_success_usd"])
    if reported_cost is None or report["p95_latency_ms"] > latency_limit_ms or reported_cost > cost_limit_usd:
        raise ValueError("Accepted report exceeds pilot limits")
    return {
        "schema": "accepted-release-v1",
        "artifact_sha256": report["artifact_sha256"],
        "report_sha256": sha256(report_path.read_bytes()).hexdigest(),
        "dataset_revision": report["dataset_revision"],
        "fixture_sha256": report["fixture_sha256"],
        "lock_sha256": report["lock_sha256"],
        "prompt_sha256": report["prompt_sha256"],
        "model_id": report["model_id"],
        "latency_limit_ms": latency_limit_ms,
        "cost_limit_usd": str(cost_limit_usd),
        "reviews": reviews,
    }


def check_promotion(report_path: Path, artifact: Path, baseline_path: Path) -> PromotionDecision:
    """Compare a candidate artifact's live report with an accepted revision."""
    report = _read_json(report_path)
    baseline = _read_json(baseline_path)
    failures = _report_failures(report, _artifact_sha256(artifact))
    if baseline.get("schema") != "accepted-release-v1" or not all(_digest(baseline.get(field)) for field in (
        "artifact_sha256", "report_sha256", "fixture_sha256", "lock_sha256", "prompt_sha256"
    )) or not isinstance(baseline.get("model_id"), str):
        failures.add("invalid_accepted_baseline")
    reviews = baseline.get("reviews")
    if not isinstance(reviews, dict) or set(reviews) != set(REQUIRED_REVIEWS) or any(
        not isinstance(value, str) or not fullmatch(r"[A-Za-z0-9_.:/-]{1,100}", value)
        for value in reviews.values()
    ):
        failures.add("external_reviews_missing")
    if report.get("dataset_revision") != baseline.get("dataset_revision") or report.get("fixture_sha256") != baseline.get("fixture_sha256"):
        failures.add("baseline_dataset_mismatch")
    latency_limit = baseline.get("latency_limit_ms")
    cost_limit = _decimal(baseline.get("cost_limit_usd"))
    if not _nonnegative_number(latency_limit) or cost_limit is None:
        failures.add("baseline_limits_missing")
    else:
        if _nonnegative_number(report.get("p95_latency_ms")) and report["p95_latency_ms"] > latency_limit:
            failures.add("latency_regression")
        cost = _decimal(report.get("cost_per_success_usd"))
        if cost is not None and cost > cost_limit:
            failures.add("cost_regression")
    return PromotionDecision(not failures, tuple(sorted(failures)))


def _write_private(path: Path, value: dict) -> None:
    if path.is_symlink():
        raise ValueError("Choose a new acceptance output file")
    fd = open_fd(path, O_WRONLY | O_CREAT | O_EXCL, 0o600)
    with fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(dumps(value, sort_keys=True, indent=2) + "\n")


def main() -> int:
    """Record approved revisions or check candidates without exposing report data."""
    parser = ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    check = subparsers.add_parser("check")
    check.add_argument("--report", type=Path, required=True)
    check.add_argument("--artifact", type=Path, required=True)
    check.add_argument("--baseline", type=Path, required=True)
    record = subparsers.add_parser("record")
    record.add_argument("--report", type=Path, required=True)
    record.add_argument("--artifact", type=Path, required=True)
    record.add_argument("--output", type=Path, required=True)
    for name in REQUIRED_REVIEWS:
        record.add_argument(f"--{name.replace('_', '-')}-review", required=True)
    record.add_argument("--latency-limit-ms", type=float, required=True)
    record.add_argument("--cost-limit-usd", type=Decimal, required=True)
    args = parser.parse_args()
    try:
        if args.command == "record":
            reviews = {name: getattr(args, f"{name}_review") for name in REQUIRED_REVIEWS}
            accepted = record_acceptance(args.report, args.artifact, reviews=reviews,
                                         latency_limit_ms=args.latency_limit_ms,
                                         cost_limit_usd=args.cost_limit_usd)
            _write_private(args.output, accepted)
            print(dumps({"recorded": True}, sort_keys=True))
            return 0
        decision = check_promotion(args.report, args.artifact, args.baseline)
        print(decision.to_json())
        return 0 if decision.passed else 1
    except (OSError, ValueError):
        print(dumps({"passed": False, "failures": [{"code": "promotion_input_invalid",
              "message": "A required input is missing, malformed, or too large."}]}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
