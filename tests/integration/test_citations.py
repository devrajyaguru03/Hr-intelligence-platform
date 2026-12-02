"""DEV-92 citation HTTP requests against real restricted PostgreSQL logins."""

from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from test_authorization import authorized, login
from test_passage_retrieval import passage, PROFILE, QueryFake
from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.passages import PostgresPassageReader
from hr_intelligence_platform.backend.application.auth import AuthenticationService
from hr_intelligence_platform.backend.application.citations import CitationService
from hr_intelligence_platform.backend.domain.identity import Membership, TrustedScope, VerifiedIdentity
from hr_intelligence_platform.backend.main import create_app

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("change", ["revoked", "deleted", "superseded", "tenant", "principal"])
def test_citation_rechecks_visibility_on_subsequent_http_fetch(authorized, change):
    admin, tenant, principal, *_ = authorized
    ref = passage(admin, tenant, principal, [1, 0, 0])
    scope = TrustedScope(tenant_id=tenant, principal_id=principal, capabilities={"documents:read"})
    verifier, memberships, security_audit = Mock(), Mock(), Mock()
    verifier.verify.return_value = VerifiedIdentity(issuer="https://example.test", subject="synthetic")
    memberships.resolve.return_value = Membership(scope=scope, active=True)
    auth = AuthenticationService(verifier, memberships, security_audit)
    path = f"/v1/documents/{ref.document_id}/versions/{ref.document_version_id}/pages/{ref.page}"
    with login("hr_retrieval") as retrieval, login("hr_app") as app:
        embedder = QueryFake()
        reader = PostgresPassageReader(retrieval, embedder, PROFILE, PostgresAuditWriter(app))
        with TestClient(create_app(authentication=auth, citations=CitationService(reader))) as client:
            client.headers["Authorization"] = "Bearer synthetic"
            # Every returned search citation resolves to its original page/chunk.
            for item in reader.search(scope, "synthetic", 8):
                resolved = client.get(
                    f"/v1/documents/{item.document_id}/versions/{item.document_version_id}/pages/{item.page}")
                assert resolved.status_code == 200
                assert item.model_dump(mode="json") in resolved.json()["chunks"]
            assert client.get(path).json()["chunks"] == [ref.model_dump(mode="json")]
            assert client.get(path.replace(f"/versions/{ref.document_version_id}",
                                           f"/versions/{uuid4()}")).status_code == 404
            assert client.get(path.rsplit("/", 1)[0] + "/999").status_code == 404
            if change == "revoked":
                admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE document_id=%s",
                              (ref.document_id,))
            elif change == "deleted":
                admin.execute("UPDATE app.documents SET deleted_at=clock_timestamp() WHERE document_id=%s",
                              (ref.document_id,))
            elif change == "superseded":
                # A different active version makes the previous citation invisible.
                version = admin.execute("INSERT INTO app.document_versions "
                    "(tenant_id,document_id,version_id,content_hash,pdf_bytes,profile_id,uploader_id) "
                    "SELECT tenant_id,document_id,gen_random_uuid(),sha256(pdf_bytes || ' revised'::bytea),"
                    "pdf_bytes || ' revised'::bytea,profile_id,uploader_id FROM app.document_versions "
                    "WHERE version_id=%s RETURNING version_id", (ref.document_version_id,)).fetchone()[0]
                admin.execute("UPDATE app.documents SET active_version_id=%s WHERE document_id=%s",
                              (version, ref.document_id))
            else:
                scope = scope.model_copy(update={"tenant_id" if change == "tenant" else "principal_id": uuid4()})
                memberships.resolve.return_value = Membership(scope=scope, active=True)
            response = client.get(path)
            assert response.status_code == 404
            assert response.json()["message"] == "Object not found"
            assert ref.excerpt not in response.text
    assert admin.execute("SELECT count(*) FROM app.audit_events WHERE action='denied_access' "
                         "AND outcome='denied'").fetchone()[0] >= 3
