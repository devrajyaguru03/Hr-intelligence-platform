"""DEV-105: complete synthetic enforcement suite through restricted API and worker."""

import os
from pathlib import Path
from argparse import Namespace
import sys

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest

from test_authorization import ROLE_SETTINGS, private_dsn
from evals.api_worker import ApiWorkerExecutor
from evals.fixtures import load_fixtures
from evals.postgres_environment import PostgresSuiteEnvironment
from evals.release_runner import run_suite
from hr_intelligence_platform.backend.adapters.migrations import apply_migrations

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(sys.platform != "linux", reason="Requires isolated Linux PDF worker")]
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def suite_database(database, monkeypatch):
    """Install one fresh database with four separately scoped runtime logins."""
    admin, dsn = database
    dbname = conninfo_to_dict(dsn)["dbname"]
    with psycopg.connect(private_dsn("MIGRATION_ROLE_TEST_DATABASE_URL", dbname),
                         autocommit=True, connect_timeout=5) as deploy:
        apply_migrations(deploy, ROOT / "migrations")
    for setting in ROLE_SETTINGS.values():
        monkeypatch.setenv(setting.value, private_dsn(setting.value, dbname))
    monkeypatch.setenv("MIGRATION_TEST_DATABASE_URL", dsn)
    return admin


@pytest.mark.parametrize("split", ["development", "held_out"])
def test_complete_api_worker_suite_retains_real_regressions(suite_database, tmp_path, split, record_property) -> None:
    """Run every case using actual adapters; retain answer-key/API disagreements."""
    admin = suite_database
    tokenizer = os.getenv("HR_TEST_TOKENIZER_PATH")
    if not tokenizer:
        pytest.fail("Provision HR_TEST_TOKENIZER_PATH for evaluation integration checks")
    fixtures = load_fixtures(split)
    with PostgresSuiteEnvironment(fixtures, admin, Path(tokenizer)) as environment:
        report = run_suite(ApiWorkerExecutor(fixtures, environment), split=split)
    (tmp_path / "evaluation.json").write_text(report.to_json())
    record_property("evaluation", report.to_json())
    assert len(report.cases) == len(fixtures.selected.cases)
    assert not any("execution_error" in case.failures for case in report.cases)
    assert not any("worker_failure" in case.failures for case in report.cases)
    assert not any("worker_unmeasured" in case.failures for case in report.cases)
    assert not any("retrieval_unmeasured" in case.failures for case in report.cases)
    assert report.p95_latency_ms is not None
    assert all(case.judge_support is None for case in report.cases)
    assert report.model_id == "scripted"
    by_id = {case.case_id: case for case in report.cases}
    for case in fixtures.selected.cases:
        if case.http_status in {401, 404}:
            assert by_id[case.id].passed, (case.id, by_id[case.id].failures)
    # The runner must retain a failed result for the existing denied-report
    # fixture/API mismatch, rather than silently change the HTTP contract.
    if split == "development":
        denied = next(case for case in fixtures.selected.cases if case.reason == "denied" and case.http_status == 200)
        result = next(case for case in report.cases if case.case_id == denied.id)
        assert "http_status" in result.failures and not report.passed


def test_release_command_creates_private_report(suite_database, tmp_path, capsys) -> None:
    """Execute the same offline entry point used by the operator's release command."""
    from evals.release_cli import release_main
    from json import loads
    from stat import S_IMODE

    path = tmp_path / "release.json"
    result = release_main(Namespace(allow_database=True, judge=False, live=False, split="development",
                                   output=str(path), publish=False, project="synthetic-evals",
                                   input_price=None, output_price=None, price_revision=None))
    assert result == 1  # Existing fixture/API mismatch must remain visible.
    saved = loads(path.read_text())
    assert saved["execution_kind"] == "scripted_enforcement" and len(saved["cases"]) == 18
    assert S_IMODE(path.stat().st_mode) == 0o600
    assert loads(capsys.readouterr().out) == saved
