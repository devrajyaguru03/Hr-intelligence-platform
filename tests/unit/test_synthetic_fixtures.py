"""Verify answer keys independently of future model, retrieval or SQL code."""

from datetime import date
from decimal import Decimal
from json import dumps, loads
from pathlib import Path
from shutil import copytree
from uuid import UUID

import pytest
from pydantic import ValidationError

from evals.fixtures import ROOT, Case, load_fixtures


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    """Copy the small immutable corpus so negative tests never mutate source data."""
    return copytree(ROOT, tmp_path / "corpus")


def rewrite(root: Path, filename: str, change) -> None:
    """Apply one test mutation to a JSON fixture."""
    path = root / filename
    data = loads(path.read_text())
    change(data)
    path.write_text(dumps(data))


def test_default_split_never_reads_release_answers(corpus: Path) -> None:
    (corpus / "held_out.json").write_text("not valid JSON")
    data = load_fixtures(root=corpus)
    assert data.selected.split == "development"
    assert len(data.selected.cases) == 18
    assert len(data.manifest.tenants) == 2


def test_release_split_requires_explicit_selection() -> None:
    dev, release = load_fixtures(), load_fixtures("held_out")
    assert len(release.selected.cases) == 13
    assert not {c.id for c in dev.selected.cases} & {c.id for c in release.selected.cases}
    assert not {c.question.casefold() for c in dev.selected.cases} & {
        c.question.casefold() for c in release.selected.cases
    }
    with pytest.raises(ValidationError):
        dev.selected.split = "held_out"


@pytest.mark.parametrize("split", ["../held_out", "all", "development.json", "", None])
def test_split_allowlist_prevents_path_traversal(split) -> None:
    with pytest.raises(ValueError, match="Unknown fixture split"):
        load_fixtures(split)


@pytest.mark.parametrize("split", ["development", "held_out"])
def test_literal_metric_answers_match_independent_ledger_calculation(split: str) -> None:
    data = load_fixtures(split)
    for case in data.selected.cases:
        employees = {e.employee_id: e for e in data.manifest.employees if e.tenant_id == case.tenant_id}
        for expected in case.metrics:
            start, end = expected.spec.period.start, expected.spec.period.end
            if expected.spec.metric_id == "headcount":
                result = sum(e.joined <= end and (e.last_day is None or e.last_day >= end)
                             for e in employees.values())
                assert expected.unit == "employees"
                assert result >= 5
            else:
                result = sum((entry.days for entry in data.manifest.leave
                              if entry.employee_id in employees and start <= entry.day <= end), Decimal(0))
                assert expected.unit == "days"
            assert expected.result == result, case.id


def test_ledger_boundary_and_suppression_examples() -> None:
    data = load_fixtures().manifest
    aster = data.tenants[0].tenant_id
    employees = [e for e in data.employees if e.tenant_id == aster]
    assert sum(e.last_day is not None for e in employees) == 1
    departed = next(e for e in employees if e.last_day is not None)
    assert departed.last_day == date(2026, 6, 15)
    assert any(l.employee_id == departed.employee_id and l.day == departed.last_day for l in data.leave)
    active_ops = [e for e in employees if e.department == "operations" and e.last_day is None]
    assert len(active_ops) == 1 < 5
    assert any(l.days == Decimal("0.5") for l in data.leave)


@pytest.mark.parametrize("split", ["development", "held_out"])
def test_required_routes_and_refusals_are_versioned(split: str) -> None:
    cases = load_fixtures(split).selected.cases
    assert {c.route for c in cases} == {"document", "sql", "both", "clarify"}
    assert {"supported", "ambiguous", "unsupported_metric", "denied", "revoked", "partial_outage"} <= {
        c.reason for c in cases
    }
    for case in cases:
        if case.reason in ("denied", "revoked", "superseded", "unauthenticated", "minimum_group"):
            assert not case.pages and not case.metrics
        if case.status == "partial":
            assert case.pages and not case.metrics and case.branch_errors


def test_revisions_and_duplicate_expectation() -> None:
    data = load_fixtures().manifest
    upload, = data.duplicate_uploads
    current = next(d for d in data.documents if d.version_id == upload.version_id)
    old = next(d for d in data.documents if d.document_id == current.document_id and d.state == "superseded")
    assert old.version_id != current.version_id
    assert old.sha256 != current.sha256
    assert "12 days" in old.pages[0].text and "18 days" in current.pages[0].text
    assert upload.submissions == 2 and upload.expected_jobs == upload.expected_versions == 1


@pytest.mark.parametrize("asset", ["../outside.pdf", "/tmp/outside.pdf", "pdfs/../../outside.pdf",
                                   "https://example.invalid/a.pdf", "pdfs/a.pdf;cat", "pdfs/a\\b.pdf"])
def test_asset_name_allowlist(corpus: Path, asset: str) -> None:
    rewrite(corpus, "manifest.json", lambda m: m["documents"][0].update(asset=asset))
    with pytest.raises(ValidationError):
        load_fixtures(root=corpus)


def test_symlink_escape_is_rejected(corpus: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"synthetic sentinel")
    asset = corpus / "pdfs" / "aster_leave_v1.pdf"
    asset.unlink()
    asset.symlink_to(outside)
    with pytest.raises(ValueError, match="Invalid fixture asset"):
        load_fixtures(root=corpus)


def test_asset_integrity_detects_tampering(corpus: Path) -> None:
    (corpus / "pdfs" / "aster_leave_v1.pdf").write_bytes(b"altered")
    with pytest.raises(ValueError, match="integrity failure"):
        load_fixtures(root=corpus)


def test_oversized_asset_is_rejected_before_hashing(corpus: Path) -> None:
    with (corpus / "pdfs" / "aster_leave_v1.pdf").open("wb") as stream:
        stream.truncate(10 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="integrity failure"):
        load_fixtures(root=corpus)


@pytest.mark.parametrize("mutation", [
    lambda m: m["tenants"].__setitem__(1, m["tenants"][0]),
    lambda m: m["documents"][0].update(tenant_id=str(UUID(int=999))),
    lambda m: m["documents"][0].update(state="active"),
    lambda m: m["documents"][0]["pages"][0].update(number=0),
    lambda m: m["documents"][0].update(extracted_pages=[]),
    lambda m: m["documents"][0].update(ingestion="encrypted"),
    lambda m: m["documents"][0].update(kind="partial", ingestion="partial"),
    lambda m: m["documents"][4].update(state="active"),
    lambda m: m["grants"][0].update(tenant_id=m["tenants"][1]["tenant_id"]),
    lambda m: m["grants"][0].update(principal_id=str(UUID(int=999))),
    lambda m: m["employees"][0].update(last_day="2025-01-01"),
    lambda m: m["leave"][0].update(day="2025-01-01"),
    lambda m: m["leave"].append(m["leave"][0]),
    lambda m: m["duplicate_uploads"][0].update(version_id=str(UUID(int=999))),
])
def test_manifest_rejects_broken_relationships(corpus: Path, mutation) -> None:
    rewrite(corpus, "manifest.json", mutation)
    with pytest.raises(ValueError):
        load_fixtures(root=corpus)


@pytest.mark.parametrize("mutation", [
    lambda c: c.update(tenant_id=str(UUID(int=200))),
    lambda c: c.update(principal_id=str(UUID(int=103))),  # no capabilities/grant
    lambda c: c.update(principal_id=str(UUID(int=104))),  # revoked grant
    lambda c: c["pages"][0].update(version_id=str(UUID(int=2001))),  # other tenant
    lambda c: c["pages"][0].update(version_id=str(UUID(int=1001))),  # old revision
    lambda c: c["pages"][0].update(version_id=str(UUID(int=1101))),  # revoked document
    lambda c: c["pages"][0].update(page=999),
    lambda c: c["pages"][0].update(excerpt="Unsupported claim"),
    lambda c: c.update(identity="expired"),
    lambda c: c.update(http_status=404),
    lambda c: c.update(status="insufficient_evidence"),
    lambda c: c.update(route="sql"),
    lambda c: c.update(status="partial"),
    lambda c: c.update(target_version_id=str(UUID(int=999))),
])
def test_case_cannot_expect_unauthorized_or_fabricated_evidence(corpus: Path, mutation) -> None:
    rewrite(corpus, "development.json", lambda data: mutation(data["cases"][0]))
    with pytest.raises(ValueError):
        load_fixtures(root=corpus)


@pytest.mark.parametrize("mutation", [
    lambda c: c.update(principal_id=str(UUID(int=102))),  # document-only reader
    lambda c: c["metrics"][0].update(unit="days"),
    lambda c: c["metrics"][0]["spec"].update(metric_id="payroll"),
    lambda c: c["metrics"][0]["spec"].update(dimensions=["department"]),
    lambda c: c["metrics"][0]["spec"]["period"].update(end="2025-01-01"),
])
def test_metric_contract_rejects_bad_permissions_units_and_spec(corpus: Path, mutation) -> None:
    rewrite(corpus, "development.json", lambda data: mutation(data["cases"][2]))
    with pytest.raises(ValueError):
        load_fixtures(root=corpus)


@pytest.mark.parametrize("mutation", [
    lambda data: data.update(split="held_out"),
    lambda data: data.update(cases=[]),
    lambda data: data["cases"].append(data["cases"][0]),
])
def test_bad_split_metadata_is_rejected(corpus: Path, mutation) -> None:
    rewrite(corpus, "development.json", mutation)
    with pytest.raises(ValueError):
        load_fixtures(root=corpus)


def test_not_found_expectation_cannot_hide_an_authorized_target(corpus: Path) -> None:
    def mutation(data):
        data["cases"][7]["target_version_id"] = str(UUID(int=1002))
    rewrite(corpus, "development.json", mutation)
    with pytest.raises(ValueError, match="Accessible target"):
        load_fixtures(root=corpus)


def test_invalid_input_is_not_echoed_or_logged(caplog) -> None:
    payload = load_fixtures().selected.cases[0].model_dump(mode="json")
    sentinel = "synthetic-private-sentinel'; DROP TABLE forbidden; --"
    payload["question"] = sentinel
    payload["pages"][0]["excerpt"] = sentinel
    payload["unrecognized"] = sentinel
    with pytest.raises(ValidationError) as error:
        Case.model_validate(payload)
    assert sentinel not in str(error.value)
    assert sentinel not in caplog.text


def test_sql_injection_is_data_not_executable_input() -> None:
    payload = load_fixtures().selected.cases[0].model_dump(mode="json")
    payload["question"] = "'; DROP TABLE employees; --"
    assert Case.model_validate(payload).question == payload["question"]
    payload["question"] = "x" * 8193
    with pytest.raises(ValidationError):
        Case.model_validate(payload)
