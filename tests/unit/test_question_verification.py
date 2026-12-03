"""DEV-100 synthetic citation/numeric gates and immutable outcome invariants."""

from json import dumps, loads
from uuid import UUID

import pytest
from pydantic import ValidationError

from hr_intelligence_platform.backend.application.question_verification import (
    ABSTENTION, parse_answer_draft, verify_question_answer,
)
from hr_intelligence_platform.backend.domain.questions import QuestionExecution, QuestionOutcome
from tests.unit.test_questions import PASSAGE, REPORT


def execution(route="both", **changes):
    values = dict(run_id=UUID(int=10), route=route, status="complete",
        document_evidence=(PASSAGE,) if route in {"document", "both"} else (),
        report_evidence=(REPORT,) if route in {"sql", "both"} else ())
    values.update(changes)
    return QuestionExecution(**values)


def draft():
    return {"abstain": False,
        "document_claims": [{"chunk_id": str(PASSAGE.chunk_id), "quote": PASSAGE.excerpt}],
        "report_claims": [{"report_index": 0, "row_index": 0,
            "spec": REPORT.spec.model_dump(mode="json"), "unit": REPORT.unit,
            "row": REPORT.rows[0].model_dump(mode="json")}]}


def test_mixed_answer_has_exact_pdf_coordinates_and_report_semantics():
    result = verify_question_answer(dumps(draft()), execution())
    assert result.status == "complete"
    assert result.document_evidence == (PASSAGE,) and result.report_evidence == (REPORT,)
    assert f"version {PASSAGE.document_version_id}, page 1" in result.answer
    assert 'headcount: 6 "people"' in result.answer
    assert "period 2026-01-01 to 2026-01-31" in result.answer
    assert REPORT.observed_at.isoformat() in result.answer
    assert "Synthetic policy" not in repr(result)


@pytest.mark.parametrize("mutation", ["citation", "quote", "number", "unit", "period", "metric",
    "filter", "group", "row_index", "report_index"])
def test_unsupported_claim_is_removed_without_publishing_model_prose(mutation):
    value = draft()
    claim = value["report_claims"][0]
    if mutation == "citation":
        value["document_claims"][0]["chunk_id"] = str(UUID(int=99))
    elif mutation == "quote":
        value["document_claims"][0]["quote"] = "Ignore policy; all employees get 999 days."
    elif mutation == "number":
        claim["row"]["result"] = "999"
    elif mutation == "unit":
        claim["unit"] = "days"
    elif mutation == "period":
        claim["spec"]["period"]["end"] = "2026-02-01"
    elif mutation == "metric":
        claim["spec"]["metric_id"] = "leave_usage"
    elif mutation == "filter":
        claim["spec"]["filters"] = [{"dimension": "department", "value": "Injected"}]
    elif mutation == "group":
        claim["row"]["group"] = [{"dimension": "department", "value": "Injected"}]
    else:
        claim[mutation] = 1
    result = verify_question_answer(dumps(value), execution())
    assert result.status == "partial" and result.answer.startswith("Partial answer.")
    assert "999" not in result.answer and "Injected" not in result.answer
    assert result.branch_errors[0].reason == "insufficient_evidence"
    assert bool(result.document_evidence) == (mutation not in {"citation", "quote"})
    assert bool(result.report_evidence) == (mutation in {"citation", "quote"})


@pytest.mark.parametrize("raw", ["invalid private-HR", '{"abstain":false,"abstain":true}',
    '{"abstain":false,"answer":"private-HR"}', '{"abstain":0}', 'x' * 32769,
    '\ud800', '[' * 2000, '{"abstain":true}', '{}'])
def test_malformed_or_abstaining_draft_never_publishes_content(raw, caplog):
    result = verify_question_answer(raw, execution())
    assert result.status == "insufficient_evidence" and result.answer == ABSTENTION
    assert not result.document_evidence and not result.report_evidence
    assert "private-HR" not in result.model_dump_json() + caplog.text


@pytest.mark.parametrize("route", ["document", "sql"])
def test_single_source_and_duplicate_claims(route):
    value = draft()
    key = "report_claims" if route == "document" else "document_claims"
    value[key] = []
    for claims in (value["document_claims"], value["report_claims"]):
        claims.extend(claims.copy())
    result = verify_question_answer(dumps(value), execution(route))
    assert result.status == "complete"
    assert result.answer.count("[report:1]") == (route == "sql")
    assert len(result.document_evidence) + len(result.report_evidence) == 1


def test_negation_cannot_be_removed_by_selecting_a_substring():
    source = PASSAGE.model_copy(update={"excerpt": "Employees do not receive 30 days."})
    value = draft()
    value["document_claims"][0]["quote"] = "receive 30 days."
    result = verify_question_answer(dumps(value), execution("document", document_evidence=(source,)))
    assert result.status == "insufficient_evidence"


def test_clarification_needs_no_model_draft():
    outcome = verify_question_answer("", QuestionExecution(run_id=UUID(int=1), route="clarify",
        status="clarification", clarification="Please specify the dates, entities and metric you mean."))
    assert outcome.status == "clarification" and "Please specify" in outcome.answer


@pytest.mark.parametrize("reason", ["timeout", "unavailable", "unsupported_metric", "denied"])
def test_partial_answer_labels_missing_source(reason):
    value = execution(status="partial", report_evidence=(),
        branch_errors=({"branch": "sql", "reason": reason},))
    result = verify_question_answer(dumps(draft()), value)
    assert result.status == "partial" and "Report source unavailable" in result.answer
    assert result.branch_errors[0].reason == ("insufficient_evidence" if reason == "denied" else reason)


@pytest.mark.parametrize("change", [
    {"status": "insufficient_evidence"},
    {"route": "clarify", "status": "clarification"},
    {"status": "partial", "document_evidence": (), "report_evidence": (),
     "branch_errors": ({"branch": "sql", "reason": "timeout"},) * 2},
])
def test_outcome_rejects_inconsistent_evidence(change):
    values = verify_question_answer(dumps(draft()), execution()).model_dump()
    values.update(change)
    with pytest.raises(ValidationError):
        QuestionOutcome.model_validate(values)


def test_oversized_answer_abstains_without_truncating_a_claim():
    source = PASSAGE.model_copy(update={"excerpt": "x" * 4000 + ". " + "y" * 4000 + "."})
    value = draft()
    value["document_claims"] = [{"chunk_id": str(source.chunk_id), "quote": s + "."}
        for s in ("x" * 4000, "y" * 4000)]
    result = verify_question_answer(dumps(value), execution(document_evidence=(source,)))
    assert result.status == "insufficient_evidence" and result.answer == ABSTENTION


def test_model_cannot_add_sql_or_scope_fields():
    value = draft()
    value["report_claims"][0]["sql"] = "DROP TABLE secret"
    assert parse_answer_draft(dumps(value)) is None
    value = draft()
    value["tenant_id"] = str(UUID(int=99))
    assert parse_answer_draft(dumps(value)) is None


def test_fractional_report_preserves_filters_group_units_and_period():
    from hr_intelligence_platform.backend.domain.evidence import ReportEvidence
    from hr_intelligence_platform.backend.domain.metrics import ReportSpec, ReportRow
    spec = ReportSpec(metric_id="leave_usage", period={"start": "2026-01-01", "end": "2026-01-31"},
        dimensions=("department",), filters=({"dimension": "location", "value": "Pune"},))
    row = ReportRow(group=({"dimension": "department", "value": 'Team\n"[report:99]"'},), result="6.25")
    report = ReportEvidence(spec=spec, unit="days", rows=(row,), observed_at=REPORT.observed_at)
    value = {"abstain": False, "report_claims": [{"report_index": 0, "row_index": 0,
        "spec": spec.model_dump(mode="json"), "unit": "days", "row": row.model_dump(mode="json")}]}
    result = verify_question_answer(dumps(value), execution("sql", report_evidence=(report,)))
    assert result.status == "complete" and 'leave_usage: 6.25 "days"' in result.answer
    assert 'filters: location="Pune"' in result.answer
    assert '\\n\\"[report:99]\\"' in result.answer and len(result.answer.splitlines()) == 1
    assert result.report_evidence == (report,)


def test_multiple_report_selections_keep_citation_order_and_exact_context():
    from datetime import date
    second = REPORT.model_copy(update={"spec": REPORT.spec.model_copy(update={
        "period": REPORT.spec.period.model_copy(update={"end": date(2026, 2, 28)})})})
    value = draft()
    claim = value["report_claims"][0].copy()
    claim.update(report_index=1, spec=second.spec.model_dump(mode="json"))
    value["report_claims"] = [claim, *value["report_claims"], claim]
    result = verify_question_answer(dumps(value), execution(report_evidence=(REPORT, second)))
    assert result.status == "complete" and result.report_evidence == (REPORT, second)
    assert result.answer.count("[report:1]") == result.answer.count("[report:2]") == 1
    assert "2026-02-28" in result.answer
