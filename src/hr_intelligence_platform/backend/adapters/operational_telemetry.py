"""Bounded metadata-only collection and fail-open, asynchronous LangSmith export."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from queue import Empty, Full, Queue
from re import fullmatch
from threading import Event, Lock, Thread
from types import MappingProxyType
from typing import Any, Literal
from uuid import UUID, uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langchain_core.outputs import LLMResult
from langsmith.run_trees import RunTree

from .document_telemetry import open_langsmith
from .model_config import GOOGLE_CHAT_MODEL
from .question_routing import ROUTING_PROMPT_REVISION
from .question_synthesis import SYNTHESIS_PROMPT_REVISION
from ..application.chunking import CHUNKER_VERSION
from ..application.ports import TelemetrySink
from ..domain.document_agent import DOCUMENT_PROMPT_REVISION
from ..domain.sql_agent import SQL_PROMPT_REVISION
from ..domain.telemetry import Operation, OperationalTrace, OperationSpan, Outcome, TokenUsage

Role = Literal["route", "document", "sql", "synthesis", "ingestion"]
_TOOLS = frozenset({"search_passages", "get_page", "list_metrics", "run_report"})
_ROLE_CHAINS = MappingProxyType({
    "document": frozenset({"document-agent"}), "sql": frozenset({"sql-agent"}),
    "ingestion": frozenset({"extract", "chunk", "embed", "stage", "publish", "failed"}),
})
_WORKFLOW_CHAINS = frozenset({"question-workflow", "route", "execute", "clarify", "merge"})
_REVISIONS = MappingProxyType({"route": ROUTING_PROMPT_REVISION, "document": DOCUMENT_PROMPT_REVISION,
              "sql": SQL_PROMPT_REVISION, "synthesis": SYNTHESIS_PROMPT_REVISION,
              "ingestion": CHUNKER_VERSION})


@dataclass
class _Collection:
    correlation_id: UUID
    trace_id: UUID = field(default_factory=uuid4)
    start: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    outcome: Outcome = "complete"
    spans: list[OperationSpan] = field(default_factory=list)
    pending: dict[UUID, tuple[UUID, UUID, Operation, datetime, Role]] = field(default_factory=dict)
    known: dict[UUID, UUID] = field(default_factory=dict)
    dropped: int = 0
    closed: bool = False
    lock: Lock = field(default_factory=Lock)


@dataclass
class EmbeddingMeasurement:
    """Only numeric usage can be retained from an embedding provider response."""

    usage: TokenUsage | None = None


class OperationalTelemetry:
    """Own a context-local collection per request/job, shared safely with child tasks."""

    def __init__(self, sink: TelemetrySink, *, embedding_dimensions: Literal[768, 1536] | None = None) -> None:
        """Inject a content-free sink; no credentials or mutable run state are global."""
        self._sink = sink
        self._dimensions = embedding_dimensions
        self._current: ContextVar[_Collection | None] = ContextVar("operational_trace", default=None)

    @contextmanager
    def trace(self, name: Literal["http_request", "ingestion"], correlation_id: UUID) -> Iterator[_Collection]:
        """Collect a bounded timeline; export failures never alter application outcomes."""
        collection = _Collection(correlation_id)
        token = self._current.set(collection)
        try:
            yield collection
        except BaseException as error:
            collection.outcome = "failed" if isinstance(error, Exception) else "cancelled"
            raise
        finally:
            self._current.reset(token)
            with collection.lock:
                collection.closed = True
                end = datetime.now(timezone.utc)
                # In-flight callbacks on cancellation must not disappear as successful work.
                for span_id, parent, operation, start, role in collection.pending.values():
                    collection.spans.append(OperationSpan(span_id=span_id, parent_id=parent,
                        name=operation, start=start, end=end, outcome="cancelled", role=role))
                collection.pending.clear()
            try:
                self._sink.emit(OperationalTrace(correlation_id=correlation_id, trace_id=collection.trace_id, name=name,
                    start=collection.start, end=end, outcome=collection.outcome,
                    spans=tuple(collection.spans), dropped_spans=collection.dropped,
                    embedding_dimensions=self._dimensions))
            except Exception:
                # Sink diagnostics may contain secrets. Do not log the exception.
                pass

    def callbacks(self, role: Role, *, chains_only: bool = False) -> list[BaseCallbackHandler]:
        """Create a metadata-only callback with a fixed application-controlled role."""
        if role not in _REVISIONS:
            raise ValueError("Invalid telemetry role")
        return [MetadataCallback(self, role, chains_only=chains_only)]

    @contextmanager
    def embedding(self) -> Iterator[EmbeddingMeasurement]:
        """Measure an embedding attempt; never accept text, vectors or raw errors."""
        key, measurement = uuid4(), EmbeddingMeasurement()
        self._start(key, None, "model", "ingestion")
        try:
            yield measurement
        except BaseException as error:
            self._end(key, "failed" if isinstance(error, Exception) else "cancelled")
            raise
        else:
            self._end(key, "complete", measurement.usage)

    def _start(self, key: UUID, parent_key: UUID | None, name: Operation, role: Role) -> None:
        collection = self._current.get()
        if collection is None or not isinstance(key, UUID):
            return
        with collection.lock:
            if collection.closed or key in collection.known:
                return
            if len(collection.known) >= 256:
                collection.dropped += 1
                return
            span_id = uuid4()
            parent = collection.known.get(parent_key, collection.trace_id)
            collection.known[key] = span_id
            collection.pending[key] = (span_id, parent, name, datetime.now(timezone.utc), role)

    def _end(self, key: UUID, outcome: Outcome, usage: TokenUsage | None = None) -> None:
        collection = self._current.get()
        if collection is None:
            return
        with collection.lock:
            pending = collection.pending.pop(key, None)
            if pending is None or collection.closed:
                return
            span_id, parent, name, start, role = pending
            collection.spans.append(OperationSpan(span_id=span_id, parent_id=parent,
                name=name, start=start, end=datetime.now(timezone.utc), outcome=outcome,
                usage=usage, role=role))


class MetadataCallback(BaseCallbackHandler):
    """Discard framework inputs, outputs, metadata and errors before retaining any data."""

    run_inline = True

    def __init__(self, telemetry: OperationalTelemetry, role: Role, *, chains_only: bool = False) -> None:
        """Bind one trusted role; run state remains in the owner's context-local buffer."""
        self._telemetry, self._role = telemetry, role
        self._chains_only = chains_only

    def on_chain_start(self, serialized: dict[str, Any] | None, inputs: Any, *,
                       run_id: UUID, parent_run_id: UUID | None = None, **kwargs: Any) -> None:
        """Record only known graph node names, ignoring all state and serialization."""
        name = kwargs.get("name")
        allowed = _WORKFLOW_CHAINS if self._chains_only else _ROLE_CHAINS.get(self._role, frozenset())
        if isinstance(name, str) and name in allowed:
            self._telemetry._start(run_id, parent_run_id, name, self._role)

    def on_chain_end(self, outputs: Any, *, run_id: UUID, **kwargs: Any) -> None:
        """Record completion without inspecting or copying nested graph state."""
        self._telemetry._end(run_id, "complete")

    def on_chain_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        """Discard exception text and traceback, preserving only failure/cancellation."""
        self._telemetry._end(run_id, "failed" if isinstance(error, Exception) else "cancelled")

    def on_chat_model_start(self, serialized: dict[str, Any], messages: list[list[BaseMessage]], *,
                            run_id: UUID, parent_run_id: UUID | None = None, **kwargs: Any) -> None:
        """Record model timing without retaining messages or provider metadata."""
        if not self._chains_only:
            self._telemetry._start(run_id, parent_run_id, "model", self._role)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        """Read only bounded numeric token fields; invalid/missing usage stays unknown."""
        usage = None
        try:
            message = response.generations[0][0].message
            raw = message.usage_metadata
            if isinstance(raw, dict):
                usage = TokenUsage(**{key: raw.get(key) for key in TokenUsage.model_fields})
        except (AttributeError, IndexError, TypeError, ValueError):
            pass
        self._telemetry._end(run_id, "complete", usage)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        """Discard raw model errors through the same safe failure path."""
        self.on_chain_error(error, run_id=run_id)

    def on_tool_start(self, serialized: dict[str, Any], input_str: str, *, run_id: UUID,
                      parent_run_id: UUID | None = None, **kwargs: Any) -> None:
        """Keep only allowlisted tool names; arguments and identity never enter storage."""
        name = serialized.get("name")
        if not self._chains_only and isinstance(name, str) and name in _TOOLS:
            self._telemetry._start(run_id, parent_run_id, name, self._role)

    def on_tool_end(self, output: Any, *, run_id: UUID, **kwargs: Any) -> None:
        """Record completion, or the structured tool error flag, without content."""
        self._telemetry._end(run_id, "failed" if getattr(output, "status", None) == "error" else "complete")

    def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        """Discard raw tool errors through the same safe failure path."""
        self.on_chain_error(error, run_id=run_id)


def post_operational_trace(client: Any, trace: OperationalTrace, project: str) -> None:
    """Revalidate and reconstruct all outbound fields; never forward caller dictionaries.

    Raises ValueError for unsafe configuration/records or propagates transport errors
    to the background worker, which isolates them from application processing.
    """
    if not fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", project):
        raise ValueError("Invalid telemetry project")
    trace = OperationalTrace.model_validate(trace.model_dump())
    root = RunTree(id=trace.trace_id, name=trace.name, project_name=project, ls_client=client,
        inputs={}, outputs={}, start_time=trace.start, end_time=trace.end,
        extra={"metadata": {"correlation_id": str(trace.correlation_id), "outcome": trace.outcome,
                             "metadata_only": True, "dropped_spans": trace.dropped_spans}})
    root.post()
    trees = {trace.trace_id: root}
    for span in sorted(trace.spans, key=lambda value: value.start):
        parent = trees.get(span.parent_id, root)
        metadata = {"outcome": span.outcome, "role": span.role,
                    "revision": _REVISIONS[span.role]}
        if span.name == "model":
            metadata.update(ls_provider="google_genai", ls_model_name=(
                "gemini-embedding-001" if span.role == "ingestion" else GOOGLE_CHAT_MODEL))
        if span.role == "ingestion":
            metadata.update(embedding_model="gemini-embedding-001", chunker_revision=CHUNKER_VERSION)
            if trace.embedding_dimensions is not None:
                metadata["embedding_dimensions"] = trace.embedding_dimensions
        child = parent.create_child(span.name, run_id=span.span_id,
            run_type="llm" if span.name == "model" else "tool" if span.name in _TOOLS else "chain",
            inputs={}, outputs={}, start_time=span.start, end_time=span.end,
            extra={"metadata": metadata})
        if span.usage is not None:
            child.set(usage_metadata=span.usage.model_dump())
        child.post()
        trees[span.span_id] = child


class QueuedTelemetrySink:
    """Bound memory and export I/O; overload drops telemetry rather than delaying work."""

    def __init__(self, environment: Mapping[str, str], *, capacity: int = 32) -> None:
        """Read only telemetry settings, validate nonsecret labels and own a bounded queue."""
        enabled = environment.get("HR_TELEMETRY_ENABLED", "0")
        project = environment.get("LANGSMITH_PROJECT", "hr-intelligence")
        if enabled not in ("0", "1") or not fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", project):
            raise ValueError("Invalid telemetry configuration")
        if type(capacity) is not int or not 1 <= capacity <= 128:
            raise ValueError("Invalid telemetry queue capacity")
        self._enabled, self._project = enabled == "1", project
        # Credentials stay solely in the adapter; never in records or graph state.
        self._environment = {"LANGSMITH_API_KEY": environment.get("LANGSMITH_API_KEY", "")} if self._enabled else {}
        self._queue: Queue[OperationalTrace] = Queue(maxsize=capacity)
        self._stop = Event()
        self._thread: Thread | None = None

    def start(self) -> None:
        """Start one lifespan-owned exporter when enabled; make no network call here."""
        if self._enabled and self._thread is None:
            self._thread = Thread(target=self._run, name="metadata-export", daemon=True)
            self._thread.start()

    def emit(self, trace: OperationalTrace) -> None:
        """Log safe measurements and queue immutable records without waiting for network."""
        trace = OperationalTrace.model_validate(trace.model_dump())
        self._metric("operation", correlation_id=str(trace.correlation_id), operation=trace.name,
                     outcome=trace.outcome, duration_seconds=max(0.0, (trace.end - trace.start).total_seconds()),
                     span_count=len(trace.spans), dropped_spans=trace.dropped_spans)
        for span in trace.spans:
            self._metric("operation_span", correlation_id=str(trace.correlation_id),
                         operation=span.name, role=span.role, outcome=span.outcome,
                         duration_seconds=max(0.0, (span.end - span.start).total_seconds()),
                         input_tokens=span.usage.input_tokens if span.usage else None,
                         output_tokens=span.usage.output_tokens if span.usage else None,
                         total_tokens=span.usage.total_tokens if span.usage else None)
        if self._enabled and not self._stop.is_set():
            try:
                self._queue.put_nowait(trace)
            except Full:
                self._metric("telemetry_dropped", reason="queue_full", count=1)

    def close(self) -> None:
        """Stop with a fixed shutdown budget; daemon export cannot block process exit."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.5)

    def _run(self) -> None:
        while not self._stop.is_set() or not self._queue.empty():
            try:
                trace = self._queue.get(timeout=0.1)
            except Empty:
                continue
            try:
                with open_langsmith(self._environment) as client:
                    post_operational_trace(client, trace, self._project)
            except Exception:
                self._metric("telemetry_export_failed", count=1)
            finally:
                self._queue.task_done()

    @staticmethod
    def _metric(event: str, **fields: Any) -> None:
        try:
            logging.getLogger(__name__).info(event, extra=fields)
        except Exception:
            pass  # Optional logging has the same fail-open contract as remote export.


@contextmanager
def open_operational_telemetry(environment: Mapping[str, str]) -> Iterator[OperationalTelemetry]:
    """Own the telemetry thread at a process entry point; close on partial startup failure."""
    sink = QueuedTelemetrySink(environment)
    sink.start()
    try:
        dimensions = environment.get("HR_EMBEDDING_DIMENSIONS", "768")
        if dimensions not in ("768", "1536"):
            raise ValueError("Invalid telemetry embedding dimensions")
        yield OperationalTelemetry(sink, embedding_dimensions=int(dimensions))
    finally:
        sink.close()
