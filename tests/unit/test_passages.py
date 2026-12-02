"""Offline retrieval boundary, audit, and safe failure checks."""

from contextlib import contextmanager
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import PoolTimeout

from hr_intelligence_platform.backend.adapters.passages import PostgresPassageReader
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
from hr_intelligence_platform.backend.domain.errors import (
    InaccessibleObject, IncompatibleEmbedding, InvalidRetrieval, PermissionDenied, ProviderUnavailable,
)
from hr_intelligence_platform.backend.domain.evidence import PageRef
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile

PROFILE = IndexingProfile(model="synthetic", dimensions=3, chunker_version="v1")
SCOPE = TrustedScope(tenant_id=uuid4(), principal_id=uuid4(), capabilities={"documents:read"})
REF = PageRef(document_id=uuid4(), document_version_id=uuid4(), page=1)


@pytest.fixture
def reader():
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []
    connector = Mock(role=DatabaseRole.RETRIEVAL)
    active = []

    @contextmanager
    def transaction(*args):
        active.append(True)
        try:
            yield conn
        finally:
            active.pop()

    connector.transaction.side_effect = transaction
    embedder = Mock()

    def embed(profile, query):
        assert not active, "A model call must not hold a database connection"
        return (1.0, 0.0, 0.0)

    embedder.embed_query.side_effect = embed
    audit = Mock()
    return PostgresPassageReader(connector, embedder, PROFILE, audit), conn, connector, embedder, audit


def test_search_parameterizes_untrusted_text_and_preserves_evidence(reader):
    store, conn, connector, embedder, audit = reader
    row = (REF.document_id, REF.document_version_id, 1, uuid4(), "Synthetic policy")
    conn.execute.return_value.fetchall.return_value = [row]
    query = "'; DROP TABLE search.chunks; --"
    result = store.search(SCOPE, query, 5)
    assert result[0].chunk_id == row[3] and result[0].excerpt == row[4]
    embedder.embed_query.assert_called_once_with(PROFILE, query)
    connector.transaction.assert_called_once_with(SCOPE.tenant_id, SCOPE.principal_id)
    statement, params = conn.execute.call_args.args
    assert query not in statement and "MATERIALIZED" in statement
    assert params[:4] == (SCOPE.tenant_id, "synthetic", 3, "v1")
    assert params[-1] == 5 and params[-2].to_list() == [1, 0, 0]
    event = audit.append.call_args.args[1]
    assert event.outcome == "allowed" and event.evidence_ids == (row[3],)
    assert "Synthetic policy" not in event.model_dump_json() and query not in event.model_dump_json()


def test_empty_evidence_is_an_explicit_empty_tuple(reader):
    assert reader[0].search(SCOPE, "leave policy", 5) == ()


@pytest.mark.parametrize("query,k", [("", 5), ("  ", 5), ("x" * 2049, 5),
    ("é" * 1025, 5), ("\ud800", 5), ("a\x00b", 5), (None, 5),
    ("policy", 0), ("policy", 9), ("policy", True), ("policy", "5")])
def test_invalid_input_is_rejected_before_provider_or_database(reader, query, k):
    store, _, connector, embedder, audit = reader
    with pytest.raises(InvalidRetrieval):
        store.search(SCOPE, query, k)
    connector.transaction.assert_not_called()
    embedder.embed_query.assert_not_called()
    assert audit.append.call_args.args[1].outcome == "failed"


@pytest.mark.parametrize("vector", [(), (1, 2), (0, 0, 0), (float("nan"), 0, 0),
    (float("inf"), 0, 0), (True, 0, 0), ("private", 0, 0), (10**500, 0, 0), None])
def test_incompatible_vectors_have_typed_safe_outcomes(reader, vector):
    store, _, connector, embedder, _ = reader
    embedder.embed_query.side_effect = None
    embedder.embed_query.return_value = vector
    with pytest.raises(IncompatibleEmbedding) as error:
        store.search(SCOPE, "policy", 5)
    assert "private" not in str(error.value)
    connector.transaction.assert_not_called()


@pytest.mark.parametrize("method", ["search", "page"])
def test_missing_capability_denies_without_model_or_database(reader, method):
    store, _, connector, embedder, audit = reader
    scope = SCOPE.model_copy(update={"capabilities": frozenset()})
    with pytest.raises(PermissionDenied):
        store.search(scope, "policy", 5) if method == "search" else store.page(scope, REF)
    connector.transaction.assert_not_called()
    embedder.embed_query.assert_not_called()
    assert audit.append.call_args.args[1].action == "denied_access"


def test_page_uses_exact_coordinates_and_does_not_embed(reader):
    store, conn, _, embedder, _ = reader
    conn.execute.return_value.fetchall.return_value = [
        (REF.document_id, REF.document_version_id, 1, uuid4(), "Synthetic page")]
    assert len(store.page(SCOPE, REF)) == 1
    assert conn.execute.call_args.args[1] == (
        SCOPE.tenant_id, REF.document_id, REF.document_version_id, 1, 8)
    embedder.embed_query.assert_not_called()


def test_missing_page_is_concealed_and_denial_audited(reader):
    with pytest.raises(InaccessibleObject):
        reader[0].page(SCOPE, REF)
    assert reader[4].append.call_args.args[1].outcome == "denied"


@pytest.mark.parametrize("failure", [psycopg.OperationalError("private-data"), PoolTimeout("private-data")])
def test_storage_errors_do_not_expose_details(reader, failure, caplog):
    store, conn, _, _, audit = reader
    conn.execute.side_effect = failure
    with pytest.raises(ProviderUnavailable) as error:
        store.search(SCOPE, "synthetic personal text", 5)
    assert "private-data" not in str(error.value) + caplog.text
    assert audit.append.call_args.args[1].outcome == "failed"


def test_audit_failure_prevents_returning_evidence(reader):
    reader[4].append.side_effect = ProviderUnavailable()
    with pytest.raises(ProviderUnavailable):
        reader[0].search(SCOPE, "policy", 5)


def test_malformed_database_evidence_fails_closed(reader):
    reader[1].execute.return_value.fetchall.return_value = [("invalid",)]
    with pytest.raises(ProviderUnavailable):
        reader[0].search(SCOPE, "policy", 5)


def test_provider_failure_is_audited_without_opening_database(reader):
    reader[3].embed_query.side_effect = ProviderUnavailable("Embedding unavailable")
    with pytest.raises(ProviderUnavailable):
        reader[0].search(SCOPE, "policy", 5)
    reader[2].transaction.assert_not_called()
    assert reader[4].append.call_args.args[1].outcome == "failed"


def test_database_result_cannot_exceed_requested_budget(reader):
    row = (REF.document_id, REF.document_version_id, 1, uuid4(), "Synthetic passage")
    reader[1].execute.return_value.fetchall.return_value = [row] * 9
    with pytest.raises(ProviderUnavailable):
        reader[0].search(SCOPE, "policy", 8)
    with pytest.raises(ProviderUnavailable):
        reader[0].page(SCOPE, REF)


@pytest.mark.parametrize("role", [DatabaseRole.APPLICATION, DatabaseRole.INGESTION, DatabaseRole.REPORTING])
def test_wrong_database_role_is_rejected(role):
    with pytest.raises(ValueError):
        PostgresPassageReader(Mock(role=role), Mock(), PROFILE, Mock())
