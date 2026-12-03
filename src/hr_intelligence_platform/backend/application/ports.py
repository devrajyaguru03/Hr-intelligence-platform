"""Capability-specific adapter interfaces. Access decisions belong to each operation."""

from typing import Protocol
from uuid import UUID

from ..domain.evidence import DocumentEvidence, PageRef, ReportEvidence
from ..domain.audit import AuditEvent
from ..domain.identity import Membership, SecurityEvent, TrustedScope, VerifiedIdentity
from ..domain.indexing import FailureReason, IndexedChunk, IndexingProfile, JobStatus, Lease, Submission
from ..domain.metrics import MetricDefinition, ReportSpec
from ..domain.questions import Route
from ..domain.questions import QuestionCommand, QuestionExecution, RoutingDecision
from ..domain.document_agent import DocumentAgentResult
from ..domain.sql_agent import SQLAgentResult
from ..domain.extraction import ExtractionResult
from ..domain.ingestion import IngestionSource
from ..domain.retention import RetentionPolicy, RetentionResult
from ..domain.telemetry import OperationalTrace


class TelemetrySink(Protocol):
    """Accept only validated, content-free operational records."""

    def emit(self, trace: OperationalTrace) -> None:
        """Accept a trace without blocking on network I/O; optional failures are isolated."""
        ...


class RetentionStore(Protocol):
    """Remove only expired content under an operator-controlled policy."""

    def purge(self, policy: RetentionPolicy) -> RetentionResult:
        """Commit one bounded batch or raise ProviderUnavailable, retaining data on error."""
        ...


class PdfExtractor(Protocol):
    """Extract supplied bytes after the caller has authorized the source read."""

    def extract(self, pdf: bytes) -> ExtractionResult:
        """Return bounded text/coverage or an allowlisted failure, never raw errors."""
        ...


class TextTokenizer(Protocol):
    """Provide deterministic local token boundaries without provider calls."""

    def ends(self, text: str) -> tuple[int, ...]:
        """Return nondecreasing character end offsets, one per token; raise ValueError on failure."""
        ...


class ReadinessProbe(Protocol):
    """Check whether the process can safely serve database-backed operations."""

    def check(self) -> None:
        """Return when ready; raise ProviderUnavailable if any requirement fails."""
        ...


class AuditWriter(Protocol):
    """Append content-free outcomes under a verified tenant and principal."""

    def append(self, scope: TrustedScope, event: AuditEvent) -> None:
        """Persist one event or raise ProviderUnavailable; never discard silently."""
        ...


class IdentityVerifier(Protocol):
    """Verify an access token without trusting any caller-supplied tenant scope."""

    def verify(self, token: str) -> VerifiedIdentity:
        """Return verified identity or raise AuthenticationRequired/ProviderUnavailable."""
        ...


class MembershipReader(Protocol):
    """Resolve current server-managed membership, without caching authorization."""

    def resolve(self, identity: VerifiedIdentity) -> Membership | None:
        """Return the current binding, or None; raise ProviderUnavailable on failure."""
        ...


class SecurityAudit(Protocol):
    """Append security decisions without sensitive request contents."""

    def append(self, event: SecurityEvent) -> None:
        """Persist one event or raise ProviderUnavailable; never silently discard it."""
        ...


class PassageReader(Protocol):
    """Read active, authorized passages under verified scope."""

    def search(self, scope: TrustedScope, query: str, k: int) -> tuple[DocumentEvidence, ...]:
        """Return up to k current-profile passages; empty tuple means no evidence.

        Raise InvalidRetrieval for blank/over-2048-byte text or limits outside
        1–8, IncompatibleEmbedding for invalid vectors, PermissionDenied for a
        missing read capability, and ProviderUnavailable for provider failures.
        """
        ...

    def page(self, scope: TrustedScope, ref: PageRef) -> tuple[DocumentEvidence, ...]:
        """Return up to eight page excerpts in ordinal order; recheck visibility.

        Raise InaccessibleObject for missing/revoked/inactive pages,
        PermissionDenied for missing read capability, ProviderUnavailable on I/O.
        """
        ...


class QueryEmbedder(Protocol):
    """Embed queries using the retrieval-query task in the indexed model space."""

    def embed_query(self, profile: IndexingProfile, query: str) -> tuple[float, ...]:
        """Return a finite, nonzero profile-sized vector or raise ProviderUnavailable."""
        ...


class ReportReader(Protocol):
    """Run approved aggregates under the caller's reporting scope."""

    def catalog(self, scope: TrustedScope) -> tuple[MetricDefinition, ...]:
        """Return only metrics visible to the caller."""
        ...

    def run(self, scope: TrustedScope, spec: ReportSpec) -> ReportEvidence:
        """Return at most 100 aggregate rows, preserving empty/suppressed results.

        Raise PermissionDenied for missing reporting capability, UnsupportedMetric
        for disallowed fields, ReportLimitExceeded when narrower filters are
        required, and ProviderUnavailable for storage, timeout or audit failure.
        Database adapters recheck current membership and tenant scope per read.
        """
        ...


class DocumentWriter(Protocol):
    """Submit document content and queue its version atomically."""

    def submit(self, scope: TrustedScope, document_id: UUID | None, pdf: bytes,
               profile: IndexingProfile, *, correlation_id: UUID) -> Submission:
        """Atomically persist content/job/audit; return IDs or raise InaccessibleObject/ProviderUnavailable."""
        ...


class DocumentStatusReader(Protocol):
    """Read progress and audit access under current authorization."""

    def status(self, scope: TrustedScope, job_id: UUID, *, correlation_id: UUID) -> JobStatus:
        """Return progress with an audit event, or raise InaccessibleObject/ProviderUnavailable."""
        ...


class DocumentDeleter(Protocol):
    """Remove document visibility without deleting immutable source data."""

    def delete(self, scope: TrustedScope, document_id: UUID, *, correlation_id: UUID) -> None:
        """Atomically soft-delete and audit, or raise InaccessibleObject/ProviderUnavailable."""
        ...


class JobStore(Protocol):
    """Claim work and fence all writes using the current unexpired lease."""

    def claim(self) -> Lease | None:
        """Return one leased job with verified scope, or None when idle."""
        ...

    def renew(self, lease: Lease) -> Lease:
        """Extend the current lease or raise LeaseLost."""
        ...

    def stage(self, lease: Lease, chunks: tuple[IndexedChunk, ...]) -> None:
        """Upsert page-local chunks for the leased version or raise LeaseLost."""
        ...

    def publish(self, lease: Lease, expected_chunks: int) -> None:
        """Publish only a current, complete version with matching counts."""
        ...

    def fail(self, lease: Lease, reason: FailureReason, *, retryable: bool) -> None:
        """Record an allowlisted failure code under the active lease."""
        ...


class IngestionStore(Protocol):
    """Read source/cache and persist extraction coverage under a live lease."""

    def source(self, lease: Lease) -> IngestionSource:
        """Return authorized source/profile or raise LeaseLost/ProviderUnavailable."""
        ...

    def cached(self, lease: Lease, hashes: tuple[str, ...]) -> dict[str, tuple[float, ...]]:
        """Read at most 128 exact UTF-8 SHA-256 keys in the leased tenant/profile."""
        ...

    def coverage(self, lease: Lease, result: ExtractionResult) -> None:
        """Persist actual page coverage, including failed or partial extraction."""
        ...


class Embedder(Protocol):
    """Embed a bounded batch with a specified model and dimensions."""

    def embed(self, profile: IndexingProfile, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """Return one finite vector of profile size per input or raise ProviderUnavailable."""
        ...


class AnswerModel(Protocol):
    """Model operations over a question and the authorized evidence supplied to it."""

    def route(self, question: str) -> Route:
        """Propose a typed route for permission checks or raise ProviderUnavailable."""
        ...

    def synthesize(self, question: str, passages: tuple[DocumentEvidence, ...],
                   reports: tuple[ReportEvidence, ...]) -> str:
        """Return candidate answer text for verification or raise ProviderUnavailable."""
        ...


class QuestionRouter(Protocol):
    """Propose a route without receiving identity, tools or database access."""

    async def decide(self, question: str, *, remaining_seconds: float) -> RoutingDecision:
        """Return validated classification/ambiguity or raise ProviderUnavailable; cancellation propagates."""
        ...


class AnswerSynthesizer(Protocol):
    """Select supported claims without access to identity, tools or storage."""

    async def draft(self, question: str, execution: QuestionExecution, *,
                    remaining_seconds: float) -> str:
        """Return bounded untrusted JSON or raise ProviderUnavailable; cancellation propagates."""
        ...


class DocumentBranch(Protocol):
    """Run the bounded document agent under verified, immutable scope."""

    async def run(self, scope: TrustedScope, question: str, *, run_id: UUID) -> DocumentAgentResult:
        """Return run-local authorized evidence; cancellation drains pending adapter work."""
        ...


class SQLBranch(Protocol):
    """Run the bounded SQL agent under verified, immutable scope."""

    async def run(self, scope: TrustedScope, question: str, *, run_id: UUID) -> SQLAgentResult:
        """Return checked report evidence; cancellation drains pending adapter work."""
        ...


class QuestionWorkflow(Protocol):
    """Execute a request-local graph without exposing the framework to business code."""

    async def run(self, scope: TrustedScope, command: QuestionCommand, *, run_id: UUID,
                  deadline: float) -> QuestionExecution:
        """Return merged branch execution by a monotonic deadline; deny missing capabilities."""
        ...
