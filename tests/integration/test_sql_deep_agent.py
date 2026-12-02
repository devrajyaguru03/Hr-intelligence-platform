"""SQL Deep Agent through actual restricted reporting reads and audited scope."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest

from test_reporting_catalog import reporting
from test_reports import reports
from tests.unit.test_sql_agent import ScriptedModel, call, final
from hr_intelligence_platform.backend.agents.sql import SQLAgent

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("change", ["none", "tenant", "principal", "revoked"])
def test_agent_real_role_scope_and_revocation(reports, change: str) -> None:
    """A stale scope cannot preserve a report after membership is revoked."""
    adapter, scope, admin, other, connector = reports
    if change == "tenant":
        admin.execute("DELETE FROM app.identity_memberships WHERE tenant_id=%s", (other,))
        scope = scope.model_copy(update={"tenant_id": other})
    if change == "principal":
        scope = scope.model_copy(update={"principal_id": uuid4()})

    class Model(ScriptedModel):
        def _generate(self, messages, **kwargs):
            if change == "revoked" and len(self.responses) == 1:
                admin.execute("UPDATE app.identity_memberships SET revoked_at=now() WHERE tenant_id=%s",
                              (scope.tenant_id,))
            return super()._generate(messages, **kwargs)

    model = Model(responses=[call(), final()])
    result = asyncio.run(SQLAgent(model, adapter).run(scope, "Headcount January 2026", run_id=uuid4()))
    if change == "none":
        assert result.status == "candidate"
        assert result.evidence[0].rows[0].result == Decimal(6)
        assert result.evidence[0].unit == "people"
    else:
        assert result.status == "insufficient_evidence" and not result.evidence
    with connector.transaction(scope.tenant_id, scope.principal_id) as conn:
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert conn.execute("SHOW statement_timeout").fetchone() == ("5s",)
        assert conn.execute("SELECT current_user").fetchone() == ("hr_reporting",)
    assert admin.execute("SELECT count(*) FROM app.audit_events WHERE tenant_id=%s",
                         (scope.tenant_id,)).fetchone()[0] >= 2
