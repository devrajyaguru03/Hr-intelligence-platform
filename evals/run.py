"""Compare opted-in provider candidates using only the checked-in synthetic data."""

from argparse import ArgumentParser
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime
from json import loads, dumps
from os import environ
from pathlib import Path
from re import findall, sub
from time import monotonic
from typing import Literal, cast
from uuid import UUID

from hr_intelligence_platform.backend.adapters.model_config import GOOGLE_CHAT_MODEL, GroqChatId, GoogleChatId, ModelConfig
from hr_intelligence_platform.backend.adapters.model_resources import (
    open_google_chat, open_groq_chat, open_model_resources,
)
from hr_intelligence_platform.backend.adapters.models import ChatAnswerModel, StructuredChat
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, ReportEvidence
from hr_intelligence_platform.backend.domain.metrics import Period, ReportRow, ReportSpec
from evals.fixtures import Split
from evals.release_runner import CaseExecutor, RunResult, SupportJudge, run_suite

CHAT_CANDIDATES: tuple[GoogleChatId | GroqChatId, ...] = (GOOGLE_CHAT_MODEL, "openai/gpt-oss-20b")
DATASET = Path(__file__).parent / "datasets" / "model_benchmark_v1.json"
DIMENSIONS: tuple[Literal[768, 1536], ...] = (768, 1536)
_PASSAGE_ID = r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"


def run_release_suite(executor: CaseExecutor, *, split: Split = "development",
                      judge: SupportJudge | None = None,
                      model_id: str = "scripted") -> RunResult:
    """Run the two-tenant API/worker suite with an injected isolated environment.

    Keep this entry point separate from the existing provider-benchmark CLI so
    an evaluation cannot silently make paid or privileged service calls.
    """
    return run_suite(executor, split=split, judge=judge, model_id=model_id)


def load_dataset() -> dict:
    """Load the versioned synthetic dataset shipped with this benchmark."""
    return loads(DATASET.read_text(encoding="utf-8"))


@contextmanager
def candidate_chat(candidate: str, environment: Mapping[str, str]) -> Iterator[ChatAnswerModel]:
    """Open one named candidate with a single provider attempt per operation."""
    if candidate not in CHAT_CANDIDATES:
        raise ValueError("Unknown benchmark candidate")
    if candidate.startswith("gemini-"):
        config = ModelConfig(google_chat=cast(GoogleChatId, candidate), max_attempts=1)
        context = open_google_chat(config, environment)
    else:
        config = ModelConfig(groq_chat=cast(GroqChatId, candidate), max_attempts=1)
        context = open_groq_chat(config, environment)
    with context as transport:
        yield ChatAnswerModel(StructuredChat(transport, config))


def case_evidence(case: dict, data: dict) -> tuple[tuple[DocumentEvidence, ...], tuple[ReportEvidence, ...]]:
    """Return only the synthetic evidence explicitly supplied for this case."""
    allowed = case.get("passages", [])
    passages = tuple(
        DocumentEvidence(document_id=UUID(int=1), document_version_id=UUID(int=2),
                         chunk_id=UUID(int=index), page=index, excerpt=excerpt)
        for index, (name, excerpt, _) in enumerate(data["passages"], 1) if name in allowed
    )
    reports = ()
    if case.get("headcount"):
        reports = (ReportEvidence(
            spec=ReportSpec(metric_id="headcount", period=Period(
                start=date(2026, 6, 1), end=date(2026, 6, 30),
            )),
            unit="employees", rows=(ReportRow(result=12),),
            observed_at=datetime(2026, 7, 1, tzinfo=UTC),
        ),)
    return passages, reports


def numeric_claims_match(
    answer: str, question: str, passages: tuple[DocumentEvidence, ...], reports: tuple[ReportEvidence, ...],
) -> bool:
    """Check this fixture's counts while allowing dates supplied by the question or evidence."""
    body = sub(_PASSAGE_ID, "", answer.lower())
    for report in reports:
        for day in (report.spec.period.start, report.spec.period.end):
            body = sub(rf"\b{day.isoformat()}\b", "", body)
    numbers = set(findall(r"\b\d+\b", body))
    context_years = set(findall(r"\b(?:19|20)\d{2}\b", question))
    required = ({"18"} if passages else set()) | ({"12"} if reports else set())
    return required <= numbers <= required | context_years


def score_chat(model: ChatAnswerModel, data: dict) -> dict:
    """Measure routes, evidence IDs and critical counts from actual adapter outputs."""
    rows = []
    for case in data["cases"]:
        start = monotonic()
        route_correct = model.route(case["question"]) == case["route"]
        row = {"case": case["id"], "route_correct": route_correct}
        if "expected" in case:
            passages, reports = case_evidence(case, data)
            answer = model.synthesize(case["question"], passages, reports)
            citations = set(findall(_PASSAGE_ID, answer.lower()))
            body = answer.lower()
            row["citations_correct"] = (
                citations == {str(passage.chunk_id) for passage in passages}
                and (not reports or "headcount" in body)
            )
            row["counts_correct"] = numeric_claims_match(answer, case["question"], passages, reports)
            if not passages and not reports:
                row["abstained"] = "insufficient evidence" in body
        row["seconds"] = round(monotonic() - start, 3)
        rows.append(row)
    return {
        "route_accuracy": sum(row["route_correct"] for row in rows) / len(rows),
        "cases": rows,
    }


def score_embeddings(config: ModelConfig, data: dict, environment: Mapping[str, str]) -> dict:
    """Measure exact cosine recall and rank for each synthetic search query."""
    profile = config.profile("synthetic-v1")
    start = monotonic()
    with open_model_resources(config, environment, chat=False) as resources:
        passages = data["passages"]
        vectors = resources.embedder.embed(profile, tuple(text for _, text, _ in passages))
        ranks = []
        for expected, (_, _, question) in enumerate(passages):
            query = resources.embedder.embed_query(profile, question)
            ordered = sorted(range(len(vectors)),
                             key=lambda index: sum(a * b for a, b in zip(query, vectors[index], strict=True)),
                             reverse=True)
            ranks.append(ordered.index(expected) + 1)
    return {
        "recall_at_5": sum(rank <= 5 for rank in ranks) / len(ranks),
        "mean_reciprocal_rank": sum(1 / rank for rank in ranks) / len(ranks),
        "ranks": ranks,
        "seconds": round(monotonic() - start, 3),
    }


def main() -> int:
    """Run and print aggregate scores, requiring explicit live invocation."""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Permit the synthetic provider calls")
    parser.add_argument("--release", action="store_true", help="Run the two-tenant API/worker suite")
    parser.add_argument("--allow-database", action="store_true", help="Permit disposable database access")
    parser.add_argument("--split", choices=("development", "held_out"), default="development")
    parser.add_argument("--judge", action="store_true", help="Permit paid synthetic support judging")
    parser.add_argument("--publish", action="store_true", help="Permit sanitized LangSmith publication")
    parser.add_argument("--project", default="hr-release-evaluations")
    parser.add_argument("--output", help="Create a private result file; existing files are refused")
    parser.add_argument("--artifact", help="Candidate wheel whose digest is bound to the release report")
    parser.add_argument("--input-price", help="Verified USD per million input chat tokens")
    parser.add_argument("--output-price", help="Verified USD per million output chat tokens")
    parser.add_argument("--price-revision", help="Operator pricing revision, required with prices")
    args = parser.parse_args()
    if args.release:
        from evals.release_cli import release_main

        try:
            return release_main(args)
        except Exception:
            print("Release evaluation unavailable; check disposable test configuration.")
            return 2
    if not args.live:
        parser.error("--live is required to call provider APIs")
    data = load_dataset()
    results = {"dataset": data["revision"], "chat": {}, "embeddings": {}}
    failed = False
    for candidate in CHAT_CANDIDATES:
        try:
            with candidate_chat(candidate, environ) as model:
                results["chat"][candidate] = score_chat(model, data)
        except ProviderUnavailable:
            results["chat"][candidate] = {"status": "provider_unavailable"}
            failed = True
    for dimensions in DIMENSIONS:
        config = ModelConfig(dimensions=dimensions, max_attempts=1)
        try:
            results["embeddings"][str(dimensions)] = score_embeddings(config, data, environ)
        except ProviderUnavailable:
            results["embeddings"][str(dimensions)] = {"status": "provider_unavailable"}
            failed = True
    print(dumps(results, indent=2))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
