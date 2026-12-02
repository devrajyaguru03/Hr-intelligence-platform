"""DEV-91 exact retrieval, synthetic recall, and real-role authorization checks."""

from hashlib import sha256
from json import loads, dumps
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import pytest

from test_authorization import authorized, login
from evals.retrieval import recall_at_five
from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.passages import PostgresPassageReader
from hr_intelligence_platform.backend.domain.errors import InaccessibleObject, IncompatibleEmbedding
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, PageRef
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile

pytestmark = pytest.mark.integration
DATA = loads((Path(__file__).resolve().parents[2] / "evals/datasets/retrieval_v1.json").read_text())
PROFILE = IndexingProfile(model="synthetic-dev91", dimensions=3, chunker_version="v1")


class QueryFake:
    """Supply fixed query vectors without contacting a model provider."""

    def __init__(self, vector=(1.0, 0.0, 0.0), before=None):
        self.vector = vector
        self.before = before

    def embed_query(self, profile, query):
        assert profile == PROFILE
        if self.before is not None:
            self.before()
        return tuple(self.vector)


def passage(admin, tenant, principal, vector, *, text="Synthetic DEV-91 passage",
            profile=PROFILE, active=True):
    """Seed synthetic labeled evidence as the test administrator, never a runtime role."""
    document, version, candidate_profile, embedding, chunk = (uuid4() for _ in range(5))
    admin.execute("INSERT INTO app.indexing_profiles VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                  (tenant, candidate_profile, profile.model, profile.dimensions, profile.chunker_version))
    profile_id = admin.execute("SELECT profile_id FROM app.indexing_profiles WHERE tenant_id=%s "
                               "AND model=%s AND dimensions=%s AND chunker_version=%s",
                               (tenant, profile.model, profile.dimensions, profile.chunker_version)).fetchone()[0]
    admin.execute("INSERT INTO app.documents (tenant_id,document_id,title) VALUES (%s,%s,'Synthetic')",
                  (tenant, document))
    pdf = b"%PDF-dev91-synthetic"
    admin.execute("INSERT INTO app.document_versions "
                  "(tenant_id,document_id,version_id,content_hash,pdf_bytes,profile_id,uploader_id) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                  (tenant, document, version, sha256(pdf).digest(), pdf, profile_id, principal))
    admin.execute("INSERT INTO app.document_acl "
                  "(tenant_id,document_id,subject_kind,subject_id,permission) VALUES (%s,%s,'principal',%s,'read')",
                  (tenant, document, principal))
    admin.execute("INSERT INTO search.embeddings "
                  "(tenant_id,embedding_id,profile_id,dimensions,text_hash,embedding) "
                  "VALUES (%s,%s,%s,%s,%s,%s::public.vector)",
                  (tenant, embedding, profile_id, profile.dimensions, sha256(document.bytes).digest(), dumps(vector)))
    admin.execute("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,1,0,%s,%s)",
                  (tenant, document, version, chunk, profile_id, text, embedding))
    if active:
        admin.execute("UPDATE app.documents SET active_version_id=%s WHERE tenant_id=%s AND document_id=%s",
                      (version, tenant, document))
    return DocumentEvidence(document_id=document, document_version_id=version, page=1,
                            chunk_id=chunk, excerpt=text)


@pytest.fixture
def corpus(authorized):
    admin, tenant, principal, *_ = authorized
    labels = {item["id"]: passage(admin, tenant, principal, item["vector"], text=item["text"])
              for item in DATA["passages"]}
    # Each forbidden vector is closer than every authorized leave vector.
    foreign = passage(admin, uuid4(), principal, [1, 0, 0])
    stranger = passage(admin, tenant, uuid4(), [1, 0, 0])
    staged = passage(admin, tenant, principal, [1, 0, 0], active=False)
    deleted = passage(admin, tenant, principal, [1, 0, 0])
    revoked = passage(admin, tenant, principal, [1, 0, 0])
    admin.execute("UPDATE app.documents SET deleted_at=clock_timestamp() WHERE document_id=%s",
                  (deleted.document_id,))
    admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s",
                  (revoked.document_id,))
    incompatible = passage(admin, tenant, principal, [1, 0],
                           profile=IndexingProfile(model="synthetic-dev91", dimensions=2, chunker_version="v1"))
    old_profile = passage(admin, tenant, principal, [1, 0, 0],
                          profile=PROFILE.model_copy(update={"chunker_version": "old"}))
    zero = passage(admin, tenant, principal, [0, 0, 0])
    scope = TrustedScope(tenant_id=tenant, principal_id=principal, capabilities={"documents:read"})
    return admin, scope, labels, (foreign, stranger, staged, deleted, revoked, incompatible, old_profile, zero)


@pytest.mark.parametrize("case", DATA["cases"], ids=lambda case: case["id"])
def test_exact_recall_at_five_and_closer_unauthorized_exclusion(corpus, case, record_property):
    admin, scope, labels, forbidden = corpus
    with login("hr_retrieval") as retrieval, login("hr_app") as app:
        reader = PostgresPassageReader(retrieval, QueryFake(case["vector"]), PROFILE, PostgresAuditWriter(app))
        start = perf_counter()
        result = reader.search(scope, case["question"], 5)
        elapsed_ms = (perf_counter() - start) * 1000
        expected = [labels[key].chunk_id for key in case["expected"]]
        actual = [item.chunk_id for item in result]
        recall = recall_at_five(actual, expected)
        assert recall >= 0.9
        assert not set(actual) & {item.chunk_id for item in forbidden}
        record_property("dataset", DATA["revision"])
        record_property("recall_at_5", recall)
        record_property("search_with_audit_ms", round(elapsed_ms, 3))
        assert len(result) == 5
        assert reader.page(scope, labels[case["expected"][0]]) == (labels[case["expected"][0]],)
    events = admin.execute("SELECT action,outcome,evidence_ids FROM app.audit_events WHERE tenant_id=%s",
                           (scope.tenant_id,)).fetchall()
    assert any(row[0:2] == ("access", "allowed") and set(row[2]) == set(actual) for row in events)


def test_every_page_read_rechecks_scope_and_version(corpus):
    admin, scope, labels, forbidden = corpus
    ref = labels["leave_a"]
    with login("hr_retrieval") as retrieval, login("hr_app") as app:
        reader = PostgresPassageReader(retrieval, QueryFake(), PROFILE, PostgresAuditWriter(app))
        # Profile changes do not invalidate a page citation to an active version.
        assert reader.page(scope, forbidden[5]) == (forbidden[5],)
        for inaccessible in forbidden[:5]:
            with pytest.raises(InaccessibleObject):
                reader.page(scope, inaccessible)
        assert reader.page(scope, ref) == (ref,)
        admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s",
                      (ref.document_id,))
        with pytest.raises(InaccessibleObject):
            reader.page(scope, ref)
        admin.execute("UPDATE app.documents SET active_version_id=NULL WHERE document_id=%s",
                      (labels["leave_b"].document_id,))
        with pytest.raises(InaccessibleObject):
            reader.page(scope, labels["leave_b"])
        with pytest.raises(InaccessibleObject):
            reader.page(scope, PageRef(document_id=ref.document_id,
                                      document_version_id=ref.document_version_id, page=999))


def test_revocation_during_embedding_and_empty_evidence(corpus):
    admin, scope, _, _ = corpus

    def revoke():
        admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() "
                      "WHERE tenant_id=%s AND subject_id=%s", (scope.tenant_id, scope.principal_id))

    with login("hr_retrieval") as retrieval, login("hr_app") as app:
        reader = PostgresPassageReader(retrieval, QueryFake(before=revoke), PROFILE, PostgresAuditWriter(app))
        assert reader.search(scope, "synthetic policy", 5) == ()


def test_dimension_mismatch_never_reaches_database_distance_operator(corpus):
    _, scope, _, _ = corpus
    with login("hr_retrieval") as retrieval, login("hr_app") as app:
        reader = PostgresPassageReader(retrieval, QueryFake([1, 0]), PROFILE, PostgresAuditWriter(app))
        with pytest.raises(IncompatibleEmbedding):
            reader.search(scope, "synthetic policy", 5)


def test_page_order_budget_wrong_principal_and_sql_injection_text(corpus):
    admin, scope, labels, _ = corpus
    ref = labels["leave_a"]
    profile, embedding = admin.execute("SELECT profile_id,embedding_id FROM search.chunks WHERE chunk_id=%s",
                                       (ref.chunk_id,)).fetchone()
    for ordinal in range(1, 10):
        admin.execute("INSERT INTO search.chunks VALUES (%s,%s,%s,%s,%s,1,%s,%s,%s)",
                      (scope.tenant_id, ref.document_id, ref.document_version_id, uuid4(), profile,
                       ordinal, f"Synthetic ordinal {ordinal}", embedding))
    with login("hr_retrieval") as retrieval, login("hr_app") as app:
        reader = PostgresPassageReader(retrieval, QueryFake(), PROFILE, PostgresAuditWriter(app))
        page = reader.page(scope, ref)
        assert len(page) == 8
        assert [item.excerpt for item in page] == [ref.excerpt] + [f"Synthetic ordinal {i}" for i in range(1, 8)]
        assert len(reader.search(scope, "'; DROP SCHEMA search CASCADE; --", 8)) == 8
        stranger = scope.model_copy(update={"principal_id": uuid4()})
        assert reader.search(stranger, "synthetic leave", 5) == ()
        with pytest.raises(InaccessibleObject):
            reader.page(stranger, ref)
    assert admin.execute("SELECT to_regclass('search.chunks') IS NOT NULL").fetchone() == (True,)
