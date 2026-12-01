"""Synthetic examples of question, evidence and ingestion contracts."""

from uuid import UUID

import pytest
from pydantic import ValidationError

from hr_intelligence_platform.backend.api.documents import JobStatus
from hr_intelligence_platform.backend.api.questions import QuestionRequest, QuestionResponse
from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence, ReportEvidence
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.indexing import IndexingProfile, IndexedChunk
from hr_intelligence_platform.backend.domain.metrics import ReportSpec

ID = UUID(int=1)
PASSAGE = dict(document_id=ID, document_version_id=ID, page=1, chunk_id=ID, excerpt="Policy.")
SPEC = dict(metric_id="headcount", period={"start": "2026-11-01", "end": "2026-11-30"})
REPORT = dict(spec=SPEC, unit="people", rows=[{"result": 2}], observed_at="2026-12-01T00:00:00Z")
FAILURE = {"branch": "sql", "reason": "timeout"}


@pytest.mark.parametrize(("status", "route", "fields"), [
    ("complete", "document", {"document_evidence": [PASSAGE]}),
    ("complete", "sql", {"report_evidence": [REPORT]}),
    ("complete", "both", {"document_evidence": [PASSAGE], "report_evidence": [REPORT]}),
    ("partial", "both", {"document_evidence": [PASSAGE], "branch_errors": [FAILURE]}),
    ("clarification", "clarify", {}),
    ("insufficient_evidence", "document", {}),
])
def test_question_outcome_round_trip(status, route, fields):
    outcome = QuestionResponse(run_id=ID, route=route, status=status, answer="Synthetic.", **fields)
    assert QuestionResponse.model_validate_json(outcome.model_dump_json()) == outcome


@pytest.mark.parametrize(("status", "route", "fields"), [
    ("complete", "both", {"document_evidence": [PASSAGE]}),
    ("complete", "sql", {"document_evidence": [PASSAGE]}),
    ("partial", "both", {"branch_errors": [FAILURE]}),
    ("partial", "both", {"report_evidence": [REPORT], "branch_errors": [FAILURE]}),
    ("clarification", "both", {}),
    ("insufficient_evidence", "clarify", {}),
    ("complete", "document", {"document_evidence": [PASSAGE] * 9}),
])
def test_question_outcome_rejects_conflicts(status, route, fields):
    with pytest.raises(ValidationError):
        QuestionResponse(run_id=ID, route=route, status=status, answer="Synthetic.", **fields)


@pytest.mark.parametrize("field", ["tenant_id", "principal_id", "capabilities"])
def test_public_question_rejects_identity_fields(field):
    with pytest.raises(ValidationError) as failure:
        QuestionRequest.model_validate({"question": "Who?", field: "synthetic-private-value"})
    assert "synthetic-private-value" not in str(failure.value)


@pytest.mark.parametrize("payload", [{"question": " "}, {"question": "q" * 8193},
                                     {"question": "Who?", "mode": "unknown"}])
def test_invalid_question(payload):
    with pytest.raises(ValidationError):
        QuestionRequest.model_validate(payload)


def test_scope_requires_identity_and_defaults_to_no_grants():
    with pytest.raises(ValidationError):
        TrustedScope(tenant_id=ID)
    scope = TrustedScope(tenant_id=ID, principal_id=ID)
    assert not scope.capabilities
    with pytest.raises(ValidationError):
        scope.tenant_id = UUID(int=2)


@pytest.mark.parametrize(("model", "fields"), [
    (DocumentEvidence, {**PASSAGE, "page": 0}),
    (ReportSpec, {**SPEC, "metric_id": "headcount; DROP TABLE synthetic"}),
    (ReportSpec, {**SPEC, "period": {"start": "2026-12-01", "end": "2026-11-30"}}),
    (ReportEvidence, {**REPORT, "rows": [{"result": 0}] * 101}),
    (ReportEvidence, {**REPORT, "observed_at": "2026-12-01T00:00:00"}),
    (IndexingProfile, {"model": "synthetic", "dimensions": 0, "chunker_version": "1"}),
    (IndexedChunk, {"page": 1, "ordinal": 0, "text": "Synthetic.", "embedding": [float("nan")]}),
])
def test_invalid_business_values(model, fields):
    with pytest.raises(ValidationError):
        model.model_validate(fields)


def test_job_progress_identifies_partial_coverage():
    ids = dict(document_id=ID, version_id=ID, job_id=ID)
    job = JobStatus(**ids, state="complete", total_pages=3, extracted_pages=(1, 3))
    assert job.extracted_pages == (1, 3)
    for invalid in ({"state": "failed"}, {"state": "running", "reason": "encrypted"},
                    {"state": "complete", "total_pages": 2, "extracted_pages": (3,)}):
        with pytest.raises(ValidationError):
            JobStatus(**ids, **invalid)
