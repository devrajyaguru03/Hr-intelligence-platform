"""Observable PassageReader behavior shared by a small fake and the adapter.

Real RLS and ordering are independently exercised in integration tests.
"""

from contextlib import contextmanager
from unittest.mock import Mock
from uuid import uuid4

import pytest

from hr_intelligence_platform.backend.adapters.passages import PostgresPassageReader
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
from hr_intelligence_platform.backend.application.ports import PassageReader
from hr_intelligence_platform.backend.domain.errors import InaccessibleObject, InvalidRetrieval, PermissionDenied
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, PageRef
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile


class MemoryPassages:
    """One scoped evidence item for application tests; no external services."""

    def __init__(self, scope: TrustedScope, evidence: DocumentEvidence) -> None:
        self._scope = scope
        self._evidence = evidence

    def search(self, scope: TrustedScope, query: str, k: int) -> tuple[DocumentEvidence, ...]:
        if "documents:read" not in scope.capabilities:
            raise PermissionDenied()
        if type(k) is not int or not 1 <= k <= 8 or not query.strip():
            raise InvalidRetrieval()
        return (self._evidence,) if scope == self._scope else ()

    def page(self, scope: TrustedScope, ref: PageRef) -> tuple[DocumentEvidence, ...]:
        if "documents:read" not in scope.capabilities:
            raise PermissionDenied()
        if scope != self._scope or any(getattr(ref, key) != getattr(self._evidence, key)
                                       for key in ("document_id", "document_version_id", "page")):
            raise InaccessibleObject()
        return (self._evidence,)


@pytest.fixture(params=["fake", "postgres"])
def reader_contract(request):
    scope = TrustedScope(tenant_id=uuid4(), principal_id=uuid4(), capabilities={"documents:read"})
    evidence = DocumentEvidence(document_id=uuid4(), document_version_id=uuid4(), page=1,
                                chunk_id=uuid4(), excerpt="Synthetic contract passage")
    if request.param == "fake":
        return MemoryPassages(scope, evidence), scope, evidence
    connection = Mock()
    connector = Mock(role=DatabaseRole.RETRIEVAL)

    @contextmanager
    def transaction(tenant, principal):
        connection.execute.return_value.fetchall.return_value = (
            [(evidence.document_id, evidence.document_version_id, 1, evidence.chunk_id, evidence.excerpt)]
            if (tenant, principal) == (scope.tenant_id, scope.principal_id) else [])
        yield connection

    connector.transaction.side_effect = transaction
    embedder = Mock()
    embedder.embed_query.return_value = (1.0, 0.0, 0.0)
    return PostgresPassageReader(connector, embedder,
        IndexingProfile(model="synthetic", dimensions=3, chunker_version="v1"), Mock()), scope, evidence


def test_evidence_limit_empty_scope_and_page_contract(reader_contract):
    reader: PassageReader
    reader, scope, evidence = reader_contract
    assert reader.search(scope, "policy", 1) == (evidence,)
    assert reader.page(scope, evidence) == (evidence,)
    stranger = scope.model_copy(update={"tenant_id": uuid4()})
    assert reader.search(stranger, "policy", 5) == ()
    with pytest.raises(InaccessibleObject):
        reader.page(stranger, evidence)


def test_rejected_inputs_and_capability_contract(reader_contract):
    reader, scope, _ = reader_contract
    for limit in (0, 9, True):
        with pytest.raises(InvalidRetrieval):
            reader.search(scope, "policy", limit)
    with pytest.raises(InvalidRetrieval):
        reader.search(scope, " ", 5)
    with pytest.raises(PermissionDenied):
        reader.search(scope.model_copy(update={"capabilities": frozenset()}), "policy", 5)
