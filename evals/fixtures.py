"""Offline, versioned synthetic fixtures; never a production authorization layer."""

from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
from datetime import date
from decimal import Decimal
from hashlib import sha256

from pydantic import Field

from hr_intelligence_platform.backend.domain import Contract, Text
from hr_intelligence_platform.backend.domain.identity import TrustedScope
from hr_intelligence_platform.backend.domain.metrics import ReportSpec
from hr_intelligence_platform.backend.domain.questions import BranchError, Route, Status

ROOT = Path(__file__).parent / "datasets" / "two_tenant_v1"
MAX_PDF_BYTES = 10 * 1024 * 1024
Split = Literal["development", "held_out"]
Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class Tenant(Contract):
    """Fictional tenant, identified without personal information."""

    tenant_id: UUID
    name: Text


class Principal(Contract):
    """Synthetic scope used as an expected verified identity in future tests."""

    scope: TrustedScope


class Page(Contract):
    """One-based page and its expected extracted text, empty for image pages."""

    number: Annotated[int, Field(ge=1)]
    text: str


class Document(Contract):
    """One immutable PDF version and its expected ingestion/read visibility."""

    tenant_id: UUID
    document_id: UUID
    version_id: UUID
    state: Literal["active", "superseded", "revoked", "unpublished"]
    kind: Literal["text", "malformed", "encrypted", "image_only", "partial"]
    asset: Annotated[str, Field(pattern=r"^pdfs/[a-z][a-z0-9_-]*\.pdf$")]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    pages: tuple[Page, ...]
    extracted_pages: tuple[Annotated[int, Field(ge=1)], ...]
    ingestion: Literal["complete", "unreadable", "encrypted", "unsupported", "partial"]


class Grant(Contract):
    """Document ACL entry; missing or revoked entries confer no access."""

    tenant_id: UUID
    document_id: UUID
    principal_id: UUID
    state: Literal["granted", "revoked"]


class Employee(Contract):
    """Fictional employment interval; last_day is inclusive when present."""

    tenant_id: UUID
    employee_id: UUID
    department: Literal["engineering", "operations"]
    joined: date
    last_day: date | None = None


class Leave(Contract):
    """Approved synthetic leave on one date, measured in decimal days."""

    employee_id: UUID
    day: date
    days: Annotated[Decimal, Field(gt=0, le=1, allow_inf_nan=False)]


class DuplicateUpload(Contract):
    """Two submissions expected to reuse a version/job with the same profile."""

    version_id: UUID
    profile: Key
    submissions: Literal[2]
    expected_versions: Literal[1]
    expected_jobs: Literal[1]


class Manifest(Contract):
    """Shared synthetic corpus; expected answers live in separate split files."""

    revision: Literal["two-tenant-v1"]
    tenants: tuple[Tenant, Tenant]
    principals: tuple[Principal, ...]
    documents: tuple[Document, ...]
    grants: tuple[Grant, ...]
    employees: tuple[Employee, ...]
    leave: tuple[Leave, ...]
    duplicate_uploads: tuple[DuplicateUpload, ...]


class ExpectedPage(Contract):
    """Authorized version/page and a verbatim expected supporting excerpt."""

    version_id: UUID
    page: Annotated[int, Field(ge=1)]
    excerpt: Text


class ExpectedMetric(Contract):
    """Hand-calculated aggregate for the fixture's explicitly documented rules."""

    spec: ReportSpec
    unit: Literal["employees", "days"]
    result: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class Case(Contract):
    """Question, trusted test identity, fault setup and independent answer key."""

    id: Key
    tenant_id: UUID
    principal_id: UUID
    question: Text
    target_version_id: UUID | None = None
    identity: Literal["valid", "missing", "expired"] = "valid"
    route: Route
    status: Status
    reason: Literal[
        "supported", "ambiguous", "unsupported_metric", "denied", "revoked",
        "superseded", "partial_outage", "unauthenticated", "minimum_group",
    ]
    http_status: Literal[200, 401, 404] = 200
    pages: tuple[ExpectedPage, ...] = ()
    metrics: tuple[ExpectedMetric, ...] = ()
    branch_errors: tuple[BranchError, ...] = ()


class Cases(Contract):
    """Explicitly named dataset split, never implicitly merged with another."""

    revision: Literal["two-tenant-v1"]
    split: Split
    cases: tuple[Case, ...]


class FixtureSet(Contract):
    """Validated shared corpus and exactly one selected answer-key split."""

    manifest: Manifest
    selected: Cases


def _unique(values: tuple[object, ...], label: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"Duplicate fixture {label}")


def _validate_document(doc: Document, root: Path) -> None:
    path = (root / doc.asset).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("Invalid fixture asset")
    if path.stat().st_size > MAX_PDF_BYTES or sha256(path.read_bytes()).hexdigest() != doc.sha256:
        raise ValueError("Fixture asset integrity failure")
    if tuple(page.number for page in doc.pages) != tuple(range(1, len(doc.pages) + 1)):
        raise ValueError("Non-contiguous fixture pages")
    expected_extracted = tuple(page.number for page in doc.pages if page.text)
    if doc.extracted_pages != expected_extracted:
        raise ValueError("Invalid extraction coverage")
    outcomes = {"text": "complete", "malformed": "unreadable", "encrypted": "encrypted",
                "image_only": "unsupported", "partial": "partial"}
    if doc.ingestion != outcomes[doc.kind]:
        raise ValueError("Inconsistent ingestion expectation")
    if doc.kind in ("malformed", "encrypted", "image_only") and doc.state != "unpublished":
        raise ValueError("Rejected PDF must remain unpublished")
    if doc.kind == "malformed" and doc.pages:
        raise ValueError("Malformed fixture has readable pages")
    if doc.kind != "malformed" and not doc.pages:
        raise ValueError("PDF fixture has no pages")
    if doc.kind in ("encrypted", "image_only") and doc.extracted_pages:
        raise ValueError("Unsupported fixture exposes extracted text")
    if doc.kind == "text" and len(doc.extracted_pages) != len(doc.pages):
        raise ValueError("Text fixture has incomplete coverage")
    if doc.kind == "partial" and not 0 < len(doc.extracted_pages) < len(doc.pages):
        raise ValueError("Partial fixture must expose incomplete coverage")


def _validate_manifest(manifest: Manifest, root: Path) -> None:
    tenants = {item.tenant_id for item in manifest.tenants}
    _unique(tuple(item.tenant_id for item in manifest.tenants), "tenant")
    _unique(tuple(item.scope.principal_id for item in manifest.principals), "principal")
    _unique(tuple(item.version_id for item in manifest.documents), "version")
    _unique(tuple(item.employee_id for item in manifest.employees), "employee")
    _unique(tuple((g.tenant_id, g.document_id, g.principal_id) for g in manifest.grants), "grant")
    scopes = {item.scope.principal_id: item.scope for item in manifest.principals}
    versions = {item.version_id: item for item in manifest.documents}
    employees = {item.employee_id: item for item in manifest.employees}
    if any(scope.tenant_id not in tenants for scope in scopes.values()):
        raise ValueError("Unknown principal tenant")
    documents: dict[UUID, UUID] = {}
    active: set[UUID] = set()
    for doc in manifest.documents:
        if doc.tenant_id not in tenants or documents.get(doc.document_id, doc.tenant_id) != doc.tenant_id:
            raise ValueError("Invalid document tenant")
        documents[doc.document_id] = doc.tenant_id
        if doc.state == "active":
            if doc.document_id in active:
                raise ValueError("Multiple active versions")
            active.add(doc.document_id)
        _validate_document(doc, root)
    for grant in manifest.grants:
        scope = scopes.get(grant.principal_id)
        if (scope is None or scope.tenant_id != grant.tenant_id
                or documents.get(grant.document_id) != grant.tenant_id):
            raise ValueError("Invalid cross-tenant fixture grant")
    for employee in manifest.employees:
        if employee.tenant_id not in tenants or (employee.last_day and employee.last_day < employee.joined):
            raise ValueError("Invalid employment interval")
    for leave in manifest.leave:
        employee = employees.get(leave.employee_id)
        if (employee is None or leave.day < employee.joined
                or (employee.last_day and leave.day > employee.last_day)):
            raise ValueError("Leave outside employment interval")
    _unique(tuple((item.employee_id, item.day) for item in manifest.leave), "leave day")
    if any(upload.version_id not in versions for upload in manifest.duplicate_uploads):
        raise ValueError("Unknown duplicate-upload version")


def _readable(doc: Document | None, scope: TrustedScope, manifest: Manifest) -> bool:
    return doc is not None and (
        doc.tenant_id == scope.tenant_id and doc.state == "active"
        and "documents:read" in scope.capabilities and any(
            grant.tenant_id == scope.tenant_id and grant.document_id == doc.document_id
            and grant.principal_id == scope.principal_id and grant.state == "granted"
            for grant in manifest.grants
        )
    )


def _validate_pages(
    case: Case, scope: TrustedScope, manifest: Manifest, versions: dict[UUID, Document],
) -> None:
    for page in case.pages:
        doc = versions.get(page.version_id)
        if doc is None or not _readable(doc, scope, manifest):
            raise ValueError("Expected evidence is not authorized")
        if page.page not in doc.extracted_pages or page.excerpt not in doc.pages[page.page - 1].text:
            raise ValueError("Expected passage does not match PDF page")


def _validate_metrics(case: Case, scope: TrustedScope) -> None:
    for metric in case.metrics:
        if "reports:read" not in scope.capabilities:
            raise ValueError("Expected metric is not authorized")
        if metric.spec.metric_id not in ("headcount", "leave_usage"):
            raise ValueError("Unknown fixture metric")
        if metric.spec.dimensions or metric.spec.filters:
            raise ValueError("Fixture totals are tenant-wide only")
        expected_unit = "employees" if metric.spec.metric_id == "headcount" else "days"
        if metric.unit != expected_unit:
            raise ValueError("Incorrect fixture metric unit")


def _validate_outcome(case: Case) -> None:
    sources = ({"document"} if case.pages else set()) | ({"sql"} if case.metrics else set())
    routed = {"document", "sql"} if case.route == "both" else {case.route}
    failed = {error.branch for error in case.branch_errors}
    if not (sources | failed) <= routed or sources & failed:
        raise ValueError("Case evidence conflicts with route")
    if (case.status == "clarification") != (case.route == "clarify"):
        raise ValueError("Invalid clarification expectation")
    if case.status == "complete" and sources != routed:
        raise ValueError("Complete case lacks evidence")
    if case.status == "partial" and not (sources and failed):
        raise ValueError("Partial case lacks evidence or failure")
    if case.status == "insufficient_evidence" and sources:
        raise ValueError("Abstention case exposes evidence")
    if case.http_status != 200 and (sources or case.status != "insufficient_evidence"):
        raise ValueError("HTTP error case exposes an answer")
    expected_status = {"supported": "complete", "ambiguous": "clarification", "partial_outage": "partial"}
    if case.status != expected_status.get(case.reason, "insufficient_evidence"):
        raise ValueError("Case reason conflicts with status")


def _validate_case(case: Case, manifest: Manifest) -> None:
    scopes = {item.scope.principal_id: item.scope for item in manifest.principals}
    scope = scopes.get(case.principal_id)
    if scope is None or scope.tenant_id != case.tenant_id:
        raise ValueError("Unknown case scope")
    versions = {item.version_id: item for item in manifest.documents}
    if case.target_version_id is not None and case.target_version_id not in versions:
        raise ValueError("Unknown target version")
    if case.identity != "valid":
        if case.http_status != 401 or case.reason != "unauthenticated" or case.pages or case.metrics:
            raise ValueError("Unauthenticated case exposes evidence")
    elif case.http_status == 401:
        raise ValueError("Authenticated case has inconsistent HTTP status")
    _validate_pages(case, scope, manifest, versions)
    _validate_metrics(case, scope)
    _validate_outcome(case)
    if case.http_status == 404:
        target = versions.get(case.target_version_id)
        if target is None:
            raise ValueError("Inaccessible-object case requires a target")
        if _readable(target, scope, manifest):
            raise ValueError("Accessible target cannot expect not-found")


def load_fixtures(split: Split = "development", *, root: Path = ROOT) -> FixtureSet:
    """Load one local split; raise ValueError for invalid data or unsafe references.

    Held-out answers are read only when split='held_out' is explicitly selected.
    OSError is raised for missing files. No database, environment or provider is used.
    """
    if split not in ("development", "held_out"):
        raise ValueError("Unknown fixture split")
    manifest = Manifest.model_validate_json((root / "manifest.json").read_bytes())
    selected = Cases.model_validate_json((root / f"{split}.json").read_bytes())
    if selected.split != split:
        raise ValueError("Fixture split does not match selection")
    _unique(tuple(case.id for case in selected.cases), "case")
    if not selected.cases:
        raise ValueError("Empty fixture split")
    _validate_manifest(manifest, root)
    for case in selected.cases:
        _validate_case(case, manifest)
    return FixtureSet(manifest=manifest, selected=selected)
