"""Deterministic citation and numeric verification; render only checked selections."""

from json import dumps, loads
from typing import Any

from pydantic import ValidationError

from .document_verification import verify_document_answer
from ..domain.document_agent import DocumentDraft
from ..domain.questions import AnswerDraft, BranchError, QuestionExecution, QuestionOutcome

ABSTENTION = "There is insufficient authorized evidence to answer this question."
MAX_DRAFT_BYTES = 32768


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Ambiguous answer draft")
        result[key] = value
    return result


def parse_answer_draft(raw: str) -> AnswerDraft | None:
    """Validate bounded JSON with unique keys; return None without leaking diagnostics."""
    try:
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_DRAFT_BYTES:
            return None
        return AnswerDraft.model_validate(loads(raw, object_pairs_hook=_unique_fields))
    except (ValueError, TypeError, RecursionError, ValidationError):
        return None


def verify_question_answer(raw: str, execution: QuestionExecution) -> QuestionOutcome:
    """Check exact quotes, report inputs, groupings, values and units before rendering.

    Evidence must already have been refreshed under the caller's trusted scope.
    Omit unsupported claims. If no checked claim remains, return an abstention.
    This verifies provenance and numeric fidelity, not source truth or relevance.
    No untrusted model prose is ever included in the final answer.
    """
    execution = QuestionExecution.model_validate(execution.model_dump(warnings=False))
    base = dict(run_id=execution.run_id, route=execution.route)
    if execution.status == "clarification":
        return QuestionOutcome(**base, status="clarification", answer=execution.clarification)
    draft = parse_answer_draft(raw)
    if draft is None or draft.abstain:
        draft = AnswerDraft(abstain=True)
    document = verify_document_answer(DocumentDraft(abstain=draft.abstain,
        claims=draft.document_claims).model_dump_json(), execution.document_evidence)
    lines = []
    # The document verifier returns only exact whole statements, never model prose.
    if document.evidence:
        lines.append(document.answer)
        for source in document.evidence:
            lines.append(f"PDF [{source.chunk_id}]: document {source.document_id}, "
                         f"version {source.document_version_id}, page {source.page}.")
    selected: dict[int, set[int]] = {}
    if not draft.abstain:
        for claim in draft.report_claims:
            if claim.report_index >= len(execution.report_evidence):
                continue
            source = execution.report_evidence[claim.report_index]
            if (claim.row_index >= len(source.rows) or claim.spec != source.spec
                    or claim.unit != source.unit or claim.row != source.rows[claim.row_index]):
                continue
            selected.setdefault(claim.report_index, set()).add(claim.row_index)
    reports = tuple(execution.report_evidence[i] for i in sorted(selected))
    for citation, index in enumerate(sorted(selected), start=1):
        source = execution.report_evidence[index]
        for row_index in sorted(selected[index]):
            row = source.rows[row_index]
            # JSON quoting keeps untrusted grouping/filter values distinguishable
            # from labels and escapes newlines/control characters from storage.
            grouping = ", ".join(f"{v.dimension}={dumps(v.value, ensure_ascii=False)}" for v in row.group)
            filters = ", ".join(f"{v.dimension}={dumps(v.value, ensure_ascii=False)}" for v in source.spec.filters)
            period = source.spec.period
            lines.append(f"{source.spec.metric_id}: {row.result} {dumps(source.unit, ensure_ascii=False)}; "
                f"period {period.start.isoformat()} to {period.end.isoformat()}; "
                f"group: {grouping or 'all'}; filters: {filters or 'none'}; "
                f"observed {source.observed_at.isoformat()} [report:{citation}].")
    sources = set()
    if document.evidence:
        sources.add("document")
    if reports:
        sources.add("sql")
    expected = {"document", "sql"} if execution.route == "both" else {execution.route}
    failures = {item.branch: item.reason for item in execution.branch_errors}
    errors = tuple(BranchError(branch=branch, reason=(failures.get(branch)
        if failures.get(branch) in {"timeout", "unavailable", "unsupported_metric"}
        else "insufficient_evidence")) for branch in sorted(expected - sources))
    if not sources:
        return QuestionOutcome(**base, status="insufficient_evidence", answer=ABSTENTION,
                               branch_errors=errors)
    status = "complete" if sources == expected else "partial"
    if status == "partial":
        lines.insert(0, "Partial answer. " + " ".join(
            f"{'Document' if error.branch == 'document' else 'Report'} source unavailable "
            f"({error.reason})." for error in errors))
    answer = "\n".join(lines)
    if len(answer) > 8192 or "\x00" in answer:
        return QuestionOutcome(**base, status="insufficient_evidence", answer=ABSTENTION)
    return QuestionOutcome(**base, status=status, answer=answer,
        document_evidence=document.evidence, report_evidence=reports, branch_errors=errors)
