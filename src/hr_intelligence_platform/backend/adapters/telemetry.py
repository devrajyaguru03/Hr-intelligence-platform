"""Export only allowlisted telemetry from the synthetic model POC."""

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from re import fullmatch
from typing import Literal
from uuid import UUID

from langsmith import Client
from langsmith.run_trees import RunTree
from requests import Session
from urllib3.util import Retry

from .model_config import GoogleChatId, ModelConfigurationError, model_key

Step = Literal["route", "synthesize", "embed_documents", "embed_query", "provider_attempt"]
Outcome = Literal["complete", "daily_quota", "unavailable"]
Provider = Literal["google", "groq"]
Model = GoogleChatId | Literal["openai/gpt-oss-20b", "gemini-embedding-001"]
_ENDPOINT = "https://api.smith.langchain.com"


@dataclass(frozen=True, slots=True)
class ModelSpan:
    """Timing and safe labels for a synthetic operation or provider attempt."""

    name: Step
    start: datetime
    end: datetime
    outcome: Outcome
    provider: Provider | None = None
    model: Model | None = None
    children: tuple["ModelSpan", ...] = ()


@dataclass(frozen=True, slots=True)
class ModelTrace:
    """A complete synthetic POC run with no model content."""

    run_id: UUID
    start: datetime
    end: datetime
    outcome: Outcome
    steps: tuple[ModelSpan, ...]


def export_model_trace(trace: ModelTrace, environment: Mapping[str, str]) -> bool:
    """Export one synthetic trace, returning False when the telemetry service fails.

    Raise ModelConfigurationError for missing credentials or an invalid project name.
    """
    key = model_key(environment, "LANGSMITH_API_KEY")
    project = environment.get("LANGSMITH_PROJECT") or "hr-intelligence-poc"
    if not fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", project):
        raise ModelConfigurationError("Invalid LANGSMITH_PROJECT")
    try:
        with Session() as session:
            session.trust_env = False
            session.max_redirects = 0
            _export(trace, project, key.get_secret_value(), session)
    except Exception:
        # Optional telemetry errors can contain sensitive service details.
        return False
    return True


def _export(trace: ModelTrace, project: str, key: str, session: Session) -> None:
    with closing(Client(
        api_urls={_ENDPOINT: key},
        session=session,
        timeout_ms=2_000,
        retry_config=Retry(total=0),
        auto_batch_tracing=False,
        hide_inputs=True,
        hide_outputs=True,
        omit_traced_runtime_info=True,
        tracing_mode="langsmith",
        tracing_sampling_rate=1.0,
    )) as client:
        root = RunTree(
            id=trace.run_id, name="synthetic-model-poc", project_name=project,
            ls_client=client, inputs={}, outputs={}, start_time=trace.start, end_time=trace.end,
            extra={"metadata": {"synthetic": True, "outcome": trace.outcome}},
        )
        root.post()
        for step in trace.steps:
            _post_step(root, step)


def _post_step(parent: RunTree, step: ModelSpan) -> None:
    metadata = {"outcome": step.outcome}
    if step.provider is not None:
        metadata["provider"] = step.provider
    if step.model is not None:
        metadata["model"] = step.model
    run = parent.create_child(
        step.name, inputs={}, outputs={}, start_time=step.start, end_time=step.end,
        extra={"metadata": metadata},
    )
    run.post()
    for child in step.children:
        _post_step(run, child)
