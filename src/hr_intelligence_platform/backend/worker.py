"""Composition entry point for ingestion capabilities."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from os import environ

from .adapters.model_config import model_config_from_environment
from .adapters.model_resources import open_model_resources
from .adapters.jobs import PostgresJobStore
from .adapters.postgres import DatabaseRole, PostgresConnector
from .adapters.resources import open_connector
from .application.ports import Embedder, JobStore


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
