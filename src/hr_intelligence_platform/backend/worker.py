"""Composition entry point for ingestion capabilities."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from os import environ
from pathlib import Path
import sys
from typing import Literal

from .adapters.model_config import model_config_from_environment
from .adapters.model_resources import open_model_resources
from .adapters.jobs import PostgresJobStore
from .adapters.postgres import DatabaseRole, PostgresConnector
from .adapters.resources import open_connector
from .adapters.pdf_extraction import BoundedPdfExtractor
from .adapters.readiness import PostgresReadiness
from .adapters.tokenization import GoogleTokenizer
from .application.chunking import PageChunker
from .application.lease_heartbeat import LeaseHeartbeat
from .application.pdf_ingestion import IngestionAttempt, MAX_BATCH_TEXTS
from .application.ports import Embedder, IngestionStore, JobStore, PdfExtractor
from .domain.errors import LeaseLost, ProviderUnavailable
from .graphs.pdf_ingestion import run_ingestion
from .adapters.operational_telemetry import OperationalTelemetry, open_operational_telemetry


@dataclass(frozen=True, slots=True)
class WorkerDependencies:
    """Dependencies supplied by the worker launcher to its ingestion workflow."""

    jobs: JobStore
    embedder: Embedder


def postgres_worker_dependencies(connector: PostgresConnector, embedder: Embedder) -> WorkerDependencies:
    """Compose the fenced job store and supplied embedder for an ingestion launcher.

    Raises ValueError if the connector does not use the ingestion role.
    """
    return WorkerDependencies(jobs=PostgresJobStore(connector), embedder=embedder)


@contextmanager
def worker_resources(
    build_dependencies: Callable[[PostgresConnector], WorkerDependencies],
) -> Iterator[WorkerDependencies]:
    """Build ingestion dependencies within the lifetime of the worker's scoped pool."""
    config = model_config_from_environment(environ, chat=False)
    with ExitStack() as stack:
        models = (
            stack.enter_context(open_model_resources(config, environ, chat=False))
            if config is not None else None
        )
        connector = stack.enter_context(open_connector(DatabaseRole.INGESTION))
        dependencies = build_dependencies(connector)
        yield replace(dependencies, embedder=models.embedder) if models is not None else dependencies


def process_next(dependencies: WorkerDependencies, storage: IngestionStore,
                 extractor: PdfExtractor, chunker: PageChunker, *, batch_size: int = 4,
                 heartbeat_seconds: float = 20.0,
                 telemetry: OperationalTelemetry | None = None) -> Literal['idle', 'complete', 'failed', 'retry', 'lease_lost']:
    """Claim and run one job; preserve durable progress on failure and always stop renewal.

    Raises ProviderUnavailable for claim/storage failure when retry cannot be
    recorded. A lost lease is never used to mark failure or publish a version.
    """
    if type(batch_size) is not int or not 1 <= batch_size <= MAX_BATCH_TEXTS:
        raise ValueError('Invalid worker batch size')
    if type(heartbeat_seconds) not in (int, float) or not 0 < heartbeat_seconds <= 20:
        raise ValueError('Invalid worker heartbeat interval')
    lease = dependencies.jobs.claim()
    if lease is None:
        return 'idle'
    context = telemetry.trace("ingestion", lease.submission.job_id) if telemetry else nullcontext()
    with context as operation:
        def finish(outcome: Literal['complete', 'failed', 'retry', 'lease_lost']) -> Literal['complete', 'failed', 'retry', 'lease_lost']:
            if operation is not None:
                operation.outcome = outcome
            return outcome

        try:
            with LeaseHeartbeat(dependencies.jobs, lease, interval=heartbeat_seconds) as heartbeat:
                attempt = IngestionAttempt(dependencies.jobs, storage, extractor, chunker,
                                           dependencies.embedder, lease, heartbeat.check,
                                           batch_size=batch_size)
                return finish(run_ingestion(attempt, callbacks=tuple(telemetry.callbacks("ingestion")) if telemetry else ()))
        except LeaseLost:
            return finish('lease_lost')
        except ProviderUnavailable:
            try:
                dependencies.jobs.fail(lease, 'unavailable', retryable=True)
            except LeaseLost:
                return finish('lease_lost')
            return finish('retry')
        except ValueError:
            try:
                dependencies.jobs.fail(lease, 'limit_exceeded', retryable=False)
            except LeaseLost:
                return finish('lease_lost')
            return finish('failed')


def main() -> int:
    """Process one queued job using operator configuration; emit only a safe outcome.

    Requires enabled model resources and an already-provisioned tokenizer on
    Linux. No model request occurs if the queue is idle. Returns nonzero for
    configuration/provider failure without printing raw diagnostic values.
    """
    from .adapters.model_config import ModelConfigurationError

    try:
        config = model_config_from_environment(environ, chat=False)
        tokenizer_path = environ.get('HR_TOKENIZER_PATH')
        if config is None or not tokenizer_path:
            raise ValueError('Worker configuration required')
        chunker = PageChunker(GoogleTokenizer(Path(tokenizer_path)))
        with open_operational_telemetry(environ) as telemetry, open_model_resources(
                config, environ, chat=False, telemetry=telemetry) as models:
            with open_connector(DatabaseRole.INGESTION) as connector:
                PostgresReadiness((connector,)).check()
                jobs = PostgresJobStore(connector)
                outcome = process_next(WorkerDependencies(jobs, models.embedder), jobs,
                                       BoundedPdfExtractor(), chunker, batch_size=config.batch_size, telemetry=telemetry)
        sys.stdout.write(f'Ingestion outcome: {outcome}\n')
        return 0
    except (ModelConfigurationError, ProviderUnavailable, ValueError, RuntimeError):
        sys.stderr.write('Ingestion unavailable; check worker configuration and dependencies\n')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
