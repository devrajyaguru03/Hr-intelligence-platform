"""Real-role RLS and revocation through the actual Document Deep Agent graph."""

import asyncio
from json import dumps

import pytest
from langchain_core.messages import AIMessage

from test_authorization import authorized, login
from test_passage_retrieval import PROFILE, QueryFake, passage
from evals.document_agent import ScriptedDocumentModel
from hr_intelligence_platform.backend.adapters.audit import PostgresAuditWriter
from hr_intelligence_platform.backend.adapters.passages import PostgresPassageReader
from hr_intelligence_platform.backend.agents.document import DocumentAgent
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from uuid import uuid4

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("change", ["none", "revoked", "tenant", "principal"])
def test_agent_uses_real_scoped_reads_and_rechecks_page_access(authorized, change):
    admin, tenant, principal, *_ = authorized
    ref = passage(admin, tenant, principal, [1, 0, 0], text="Synthetic policy: 20 leave days.")
    scope = TrustedScope(tenant_id=tenant, principal_id=principal, capabilities={"documents:read"})
    if change in {"tenant", "principal"}:
        scope = scope.model_copy(update={"tenant_id" if change == "tenant" else "principal_id": uuid4()})

    class Model(ScriptedDocumentModel):
        def _generate(self, messages, **kwargs):
            if len(messages) >= 3 and change == "revoked":
                admin.execute("UPDATE app.document_acl SET revoked_at=clock_timestamp() WHERE tenant_id=%s",
                              (tenant,))
            return super()._generate(messages, **kwargs)

    model = Model(responses=[
        AIMessage(content="", tool_calls=[{"name": "search_passages", "id": "search",
            "args": {"query": "annual leave", "k": 5}}]),
        AIMessage(content="", tool_calls=[{"name": "get_page", "id": "page",
            "args": {"document_version_id": str(ref.document_version_id), "page": 1}}]),
        AIMessage(content=dumps({"abstain": False, "claims": [{"chunk_id": str(ref.chunk_id), "quote": "Synthetic policy: 20 leave days."}]})),
    ])
    with login("hr_retrieval") as retrieval, login("hr_app") as app:
        reader = PostgresPassageReader(retrieval, QueryFake(), PROFILE, PostgresAuditWriter(app))
        result = asyncio.run(DocumentAgent(model, reader).run(scope, "annual leave", run_id=uuid4()))
    if change == "none":
        assert result.status == "candidate"
        assert ref.chunk_id in {e.chunk_id for e in result.evidence}
        assert [c.name for c in result.calls] == ["search_passages", "get_page"]
    else:
        assert result.status == "insufficient_evidence"
        assert not result.evidence
        assert ref.excerpt not in result.candidate
    events = admin.execute("SELECT action FROM app.audit_events WHERE tenant_id=%s", (scope.tenant_id,)).fetchall()
    assert events
