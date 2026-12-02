"""Deterministic verification of bounded extractive document answers."""

from json import loads
from re import split
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from ..domain.document_agent import DocumentDraft, VerifiedDocumentAnswer
from ..domain.evidence import DocumentEvidence

ABSTENTION = "Cannot answer from authorized documents."


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Ambiguous document output")
        result[key] = value
    return result


def verify_document_answer(raw: str, evidence: tuple[DocumentEvidence, ...]) -> VerifiedDocumentAnswer:
    """Normalize JSON against run-local evidence, omitting unsupported claims.

    Accept only complete source statements (exact text apart from surrounding
    whitespace), never arbitrary substrings or model-written paraphrases.
    Malformed drafts, ambiguous source identities and empty support abstain.
    This proves quotation provenance, not the truth or relevance of PDF text.
    The caller must recheck current authorization before delivering the result.
    No document text or validation diagnostics are logged or raised.
    """
    empty = VerifiedDocumentAnswer(status="insufficient_evidence", answer=ABSTENTION)
    if not isinstance(raw, str) or len(raw) > 8192 or not isinstance(evidence, tuple) or len(evidence) > 8:
        return empty
    try:
        draft = DocumentDraft.model_validate(loads(raw, object_pairs_hook=_unique_fields))
        checked = tuple(DocumentEvidence.model_validate(
            p.model_dump() if isinstance(p, DocumentEvidence) else p) for p in evidence)
    except (ValidationError, ValueError, TypeError, RecursionError):
        return empty
    if draft.abstain or not draft.claims:
        return empty
    by_id: dict[UUID, DocumentEvidence] = {}
    versions: dict[UUID, UUID] = {}
    owners: dict[UUID, UUID] = {}
    for item in checked:
        if item.chunk_id in by_id and by_id[item.chunk_id] != item:
            return empty
        if item.document_id in versions and versions[item.document_id] != item.document_version_id:
            return empty
        if item.document_version_id in owners and owners[item.document_version_id] != item.document_id:
            return empty
        by_id[item.chunk_id] = item
        versions[item.document_id] = item.document_version_id
        owners[item.document_version_id] = item.document_id
    lines: list[str] = []
    selected: dict[UUID, DocumentEvidence] = {}
    for claim in draft.claims:
        source = by_id.get(claim.chunk_id)
        if source is None:
            continue
        quote = claim.quote.strip()
        # Requiring an entire statement prevents deleting a leading negation or
        # qualifier by selecting a misleading substring from the same sentence.
        statements = {s.strip() for s in split(r"(?<=[.!?])\s+", source.excerpt) if s.strip()}
        if quote not in statements:
            continue
        line = f'“{quote}” [{source.chunk_id}]'
        if line not in lines:
            lines.append(line)
            selected[source.chunk_id] = source
    answer = "\n".join(lines)
    if not answer or len(answer) > 8192:
        return empty
    return VerifiedDocumentAnswer(status="supported", answer=answer, evidence=tuple(selected.values()))
