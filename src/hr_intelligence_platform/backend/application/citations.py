"""Resolve citation coordinates through the authorized passage port."""

from .ports import PassageReader
from ..domain.errors import InaccessibleObject, PermissionDenied, ProviderUnavailable
from ..domain.evidence import DocumentEvidence, PageRef
from ..domain.identity import TrustedScope

MAX_PAGE_EXCERPTS = 8


class CitationService:
    """Open bounded page excerpts without caching identity or visibility decisions."""

    def __init__(self, passages: PassageReader) -> None:
        """Inject the reader responsible for current authorization and access audit."""
        self._passages = passages

    def page(self, scope: TrustedScope, ref: PageRef) -> tuple[DocumentEvidence, ...]:
        """Return matching excerpts; raise concealed access or safe provider failures."""
        try:
            evidence = self._passages.page(scope, ref)
        except PermissionDenied:
            raise InaccessibleObject() from None
        if not evidence:
            raise InaccessibleObject()
        if len(evidence) > MAX_PAGE_EXCERPTS or any(
            (item.document_id, item.document_version_id, item.page)
            != (ref.document_id, ref.document_version_id, ref.page)
            for item in evidence
        ):
            raise ProviderUnavailable()
        return evidence
