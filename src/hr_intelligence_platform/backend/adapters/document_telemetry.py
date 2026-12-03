"""Export allowlisted Document Agent metadata, never framework payloads or errors."""

from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from math import isfinite
from re import fullmatch
from uuid import UUID

from langsmith import Client
from langsmith.run_trees import RunTree
from requests import Session
from urllib3.util import Retry

from .model_config import ModelConfigurationError, model_key
from ..domain.document_agent import DOCUMENT_PROMPT_REVISION, DocumentAgentResult


@contextmanager
def open_langsmith(environment: Mapping[str, str]) -> Iterator[Client]:
    """Open the fixed verified-TLS service with bounded I/O; require a process secret."""
    key = model_key(environment, "LANGSMITH_API_KEY")
    with Session() as session:
        session.trust_env = False
        session.max_redirects = 0
        with closing(Client(
            api_urls={"https://api.smith.langchain.com": key.get_secret_value()},
            session=session, timeout_ms=2_000, retry_config=Retry(total=0),
            auto_batch_tracing=False, hide_inputs=True, hide_outputs=True,
            omit_traced_runtime_info=True, tracing_mode="langsmith",
        )) as client:
            yield client


def export_document_trace(result: DocumentAgentResult, duration: float, environment: Mapping[str, str], *,
                          example_id: UUID | None = None, project: str | None = None) -> bool:
    """Export root/model/tool timings; return False on any optional telemetry failure.

    No caller metadata, question, answer, evidence text, tool arguments, identity,
    exception details or credentials are included in the exported representation.
    """
    try:
        with open_langsmith(environment) as client:
            post_document_trace(client, result, duration, project=project or
                environment.get("LANGSMITH_PROJECT", "hr-document-agent"), example_id=example_id)
        return True
    except Exception:
        return False


def post_document_trace(client: Client, result: DocumentAgentResult, duration: float, *,
                        project: str, example_id: UUID | None = None,
                        evaluation_run_id: UUID | None = None) -> None:
    """Post only explicitly reconstructed safe fields; raise safe configuration errors."""
    if not fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", project) or not isfinite(duration) or duration < 0:
        raise ModelConfigurationError("Invalid document telemetry configuration")
    if evaluation_run_id is not None and not isinstance(evaluation_run_id, UUID):
        raise ModelConfigurationError("Invalid evaluation run identity")
    result = DocumentAgentResult.model_validate(result.model_dump())
    end = datetime.now(timezone.utc)
    start = end - timedelta(seconds=duration)
    root = RunTree(id=result.run_id, name="document-agent", project_name=project, ls_client=client,
        inputs={}, outputs={}, start_time=start, end_time=end, reference_example_id=example_id,
        extra={"metadata": {"status": result.status, "tool_calls": len(result.calls),
                            "evidence_count": len(result.evidence), "prompt_revision": DOCUMENT_PROMPT_REVISION,
                            **({"evaluation_run_id": str(evaluation_run_id)} if evaluation_run_id else {})}})
    root.post()
    for span in result.spans:
        child = root.create_child(span.name, run_type="llm" if span.name == "model" else "tool",
            inputs={}, outputs={}, start_time=start + timedelta(seconds=span.offset_seconds),
            end_time=start + timedelta(seconds=span.offset_seconds + span.duration_seconds),
            extra={"metadata": {"outcome": span.outcome}})
        child.post()
