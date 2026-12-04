"""Publish content-free synthetic release scores to LangSmith on explicit opt-in."""

from __future__ import annotations

from datetime import UTC, datetime
from re import fullmatch
from uuid import UUID, uuid5

from langsmith import Client
from langsmith.utils import LangSmithNotFoundError

from evals.release_runner import RunResult


def publish_run(client: Client, result: RunResult, *, project: str,
                run_id: UUID) -> None:
    """Publish only safe hashes, scores and failure codes after explicit approval.

    No questions, answers, passages, prompts, identities or credentials enter the
    payload. The caller owns the client and controls any network authorization.
    """
    if not fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", project):
        raise ValueError("Invalid experiment project prefix")
    dataset_name = f"hr-release-{result.fixture_sha256[:16]}-{len(result.cases)}"
    dataset_metadata = {"synthetic": True, "fixture_sha256": result.fixture_sha256,
                        "split": result.split, "cases": len(result.cases)}
    if client.has_dataset(dataset_name=dataset_name):
        dataset = client.read_dataset(dataset_name=dataset_name)
        if dataset.metadata != dataset_metadata:
            raise ValueError("Existing dataset differs; use a new fixture revision")
    else:
        dataset = client.create_dataset(dataset_name, metadata=dataset_metadata)
    references = {}
    for case in result.cases:
        reference = uuid5(dataset.id, f"{case.case_id}:{case.repeat}")
        inputs = {"case_id": case.case_id, "repeat": case.repeat}
        outputs = {"gate_pass": True}
        try:
            existing = client.read_example(reference)
        except LangSmithNotFoundError:
            client.create_example(inputs=inputs, reference_outputs=outputs, dataset_id=dataset.id,
                                  example_id=reference, metadata={"synthetic": True}, split=result.split)
        else:
            if existing.dataset_id != dataset.id or existing.inputs != inputs or existing.outputs != outputs:
                raise ValueError("Existing reference differs; use a new fixture revision")
        references[(case.case_id, case.repeat)] = reference
    metadata = {
        "synthetic": True, "dataset_revision": result.dataset_revision,
        "split": result.split, "fixture_sha256": result.fixture_sha256,
        "lock_sha256": result.lock_sha256, "prompt_sha256": result.prompt_sha256,
        "model_id": result.model_id, "route_accuracy": result.route_accuracy,
        "recall_at_5": result.recall_at_5,
        "mixed_route_accuracy": result.mixed_route_accuracy,
        "p95_latency_ms": result.p95_latency_ms,
        "cost_per_success_usd": result.cost_per_success_usd,
        "passed": result.passed,
        "execution_kind": result.execution_kind,
        "pricing_revision": result.pricing_revision,
        "cost_scope": result.cost_scope,
        "citation_accuracy": result.citation_accuracy,
        "numeric_accuracy": result.numeric_accuracy,
        "mean_judge_support": result.mean_judge_support,
    }
    experiment = f"{project}-{run_id.hex}"
    client.create_project(experiment, reference_dataset_id=dataset.id, metadata=metadata,
                          num_examples=len(result.cases))
    for case in result.cases:
        case_run = uuid5(run_id, f"{case.case_id}:{case.repeat}")
        now = datetime.now(UTC)
        client.create_run("synthetic-release-case", {}, "chain", id=case_run,
                          project_name=experiment, reference_example_id=references[(case.case_id, case.repeat)],
                          start_time=now, end_time=now, outputs={},
                          extra={"metadata": {"case_id": case.case_id, "repeat": case.repeat, **metadata}})
        client.create_feedback(case_run, key="release_gate", score=float(case.passed),
                               value={"failures": list(case.failures),
                                      "recall_at_5": case.recall_at_5,
                                      "judge_support": case.judge_support,
                                      "elapsed_ms": case.elapsed_ms,
                                      "cost_usd": case.cost_usd,
                                      "token_usage": case.token_usage},
                               feedback_id=uuid5(case_run, "release-gate"), stop_after_attempt=1)
