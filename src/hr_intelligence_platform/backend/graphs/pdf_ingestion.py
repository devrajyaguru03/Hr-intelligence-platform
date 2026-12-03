"""Resumable extraction/chunk/embed/stage graph; PostgreSQL is the durable checkpoint."""

from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langchain_core.callbacks import BaseCallbackHandler
from langsmith import tracing_context

from ..application.pdf_ingestion import IngestionAttempt
from ..domain.extraction import ExtractionResult, TextChunk
from ..domain.indexing import IndexedChunk, IndexingProfile


class IngestionState(TypedDict, total=False):
    """Request-local values only; no lease token, credentials or database objects."""

    profile: IndexingProfile
    extraction: ExtractionResult
    chunks: tuple[TextChunk, ...]
    offset: int
    batch: tuple[TextChunk, ...]
    indexed: tuple[IndexedChunk, ...]
    outcome: Literal['complete', 'failed', 'retry']


def run_ingestion(attempt: IngestionAttempt, *, callbacks: tuple[BaseCallbackHandler, ...] = ()) -> Literal['complete', 'failed', 'retry']:
    """Run one bounded attempt without persistent graph state or content tracing.

    Storage/provider errors propagate to the worker's retry policy. Building per
    attempt keeps private dependencies isolated between concurrent jobs.
    """
    def extract(state: IngestionState) -> dict:
        profile, result = attempt.extract()
        return {'profile': profile, 'extraction': result}

    def extracted(state: IngestionState) -> str:
        return 'failed' if state['extraction'].status == 'failed' else 'chunk'

    def chunk(state: IngestionState) -> dict:
        chunks = attempt.chunk(state['extraction'])
        if not chunks:
            raise ValueError('No indexable chunks')
        return {'chunks': chunks, 'offset': 0}

    def embed(state: IngestionState) -> dict:
        batch = attempt.batch(state['chunks'], state['offset'])
        return {'batch': batch, 'indexed': attempt.embed(state['profile'], batch)}

    def stage(state: IngestionState) -> dict:
        attempt.stage(state['indexed'])
        return {'offset': state['offset'] + len(state['batch']), 'batch': (), 'indexed': ()}

    def staged(state: IngestionState) -> str:
        return 'publish' if state['offset'] == len(state['chunks']) else 'embed'

    def publish(state: IngestionState) -> dict:
        attempt.finish(len(state['chunks']))
        return {'outcome': 'complete'}

    def failed(state: IngestionState) -> dict:
        attempt.fail(state['extraction'])
        return {'outcome': 'retry' if state['extraction'].reason == 'unavailable' else 'failed'}

    graph = StateGraph(IngestionState)
    for name, node in (('extract', extract), ('chunk', chunk), ('embed', embed),
                       ('stage', stage), ('publish', publish), ('failed', failed)):
        graph.add_node(name, node)
    graph.add_edge(START, 'extract')
    graph.add_conditional_edges('extract', extracted, ['failed', 'chunk'])
    graph.add_edge('chunk', 'embed')
    graph.add_edge('embed', 'stage')
    graph.add_conditional_edges('stage', staged, ['embed', 'publish'])
    graph.add_edge('publish', END)
    graph.add_edge('failed', END)
    # PDF text and vectors must never enter a default LangSmith exporter. The
    # existing content-free database audits remain the operational record.
    with tracing_context(enabled=False):
        result = graph.compile().invoke({}, config={'recursion_limit': 32780, 'callbacks': list(callbacks)})
    return result['outcome']
