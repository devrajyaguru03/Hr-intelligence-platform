"""Release entry point refuses unapproved infrastructure and accidental overwrites."""

from argparse import Namespace
from pathlib import Path

import pytest

from evals.release_cli import release_main


def test_database_access_requires_explicit_flag() -> None:
    with pytest.raises(ValueError, match="allow-database"):
        release_main(Namespace(allow_database=False))


def test_judging_requires_paid_provider_flag() -> None:
    with pytest.raises(ValueError, match="requires --live"):
        release_main(Namespace(allow_database=True, judge=True, live=False))


def test_existing_report_is_refused_before_any_database_call(tmp_path: Path) -> None:
    report = tmp_path / "existing.json"
    report.write_text("retain me")
    with pytest.raises(ValueError, match="new evaluation output"):
        release_main(Namespace(allow_database=True, judge=False, live=False, output=str(report)))
    assert report.read_text() == "retain me"
