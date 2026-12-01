"""Regression checks for numeric scoring in the synthetic model benchmark."""

from evals.run import case_evidence, load_dataset, numeric_claims_match


def test_partial_answer_may_repeat_a_year_from_the_question() -> None:
    data = load_dataset()
    case = next(row for row in data["cases"] if row["id"] == "partial")
    passages, reports = case_evidence(case, data)
    assert numeric_claims_match(
        "June 2026 headcount is unavailable. Annual leave is 18 days.",
        case["question"], passages, reports,
    )
    assert not numeric_claims_match(
        "June 2026 headcount is 12. Annual leave is 18 days.",
        case["question"], passages, reports,
    )


def test_report_date_is_distinguished_from_a_headcount() -> None:
    data = load_dataset()
    case = next(row for row in data["cases"] if row["id"] == "report")
    passages, reports = case_evidence(case, data)
    assert numeric_claims_match(
        "12 employees as of 2026-06-30.", case["question"], passages, reports,
    )
    assert not numeric_claims_match(
        "13 employees as of 2026-06-30.", case["question"], passages, reports,
    )
