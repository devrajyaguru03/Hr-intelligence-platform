"""Composition entry point for ingestion capabilities."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from .adapters.postgres import DatabaseRole, PostgresConnector
from .adapters.resources import open_connector
from .application.ports import Embedder, JobStore


@dataclass(frozen=True, slots=True)
class WorkerDependencies:
    """Dependencies supplied by the worker launcher to its ingestion workflow."""

    jobs: JobStore
    embedder: Embedder


@contextmanager
def worker_resources(
    build_dependencies: Callable[[PostgresConnector], WorkerDependencies],
) -> Iterator[WorkerDependencies]:
    """Build ingestion dependencies within the lifetime of the worker's scoped pool."""
    with open_connector(DatabaseRole.INGESTION) as connector:
        yield build_dependencies(connector)
