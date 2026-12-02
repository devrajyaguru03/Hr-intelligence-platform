"""Offline extraction contracts, process cleanup and safe PDF failures."""

import subprocess
from unittest.mock import MagicMock, Mock

from pydantic import ValidationError
import pytest

from hr_intelligence_platform.backend.adapters import pdf_extraction as module
from hr_intelligence_platform.backend.adapters.pdf_extraction import BoundedPdfExtractor
from hr_intelligence_platform.backend.domain.extraction import (
    ExtractedPage, ExtractionLimits, ExtractionResult,
)


@pytest.mark.parametrize("value", [b"", b"not a PDF", b"../../private", "https://example.invalid/a.pdf", None])
def test_invalid_inputs_never_start_process(value, monkeypatch):
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    assert BoundedPdfExtractor().extract(value).reason == "invalid_pdf"
    spawn.assert_not_called()


def test_oversized_input_never_starts_process(monkeypatch):
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    assert BoundedPdfExtractor(ExtractionLimits(max_bytes=5)).extract(b"%PDF-x").reason == "limit_exceeded"
    spawn.assert_not_called()


def test_unsupported_platform_fails_closed(monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    assert BoundedPdfExtractor().extract(b"%PDF-x").reason == "unavailable"
    spawn.assert_not_called()


@pytest.fixture
def process(monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "linux")
    child = Mock(returncode=0)
    child.poll.return_value = 0
    child.communicate.return_value = (
        ExtractionResult(status="complete", total_pages=1,
                         pages=(ExtractedPage(page=1, text="synthetic text"),)).model_dump_json().encode(), None,
    )
    spawn = MagicMock()
    spawn.return_value.__enter__.return_value = child
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    return child, spawn


def test_valid_child_result_and_credentials_are_not_inherited(process):
    child, spawn = process
    result = BoundedPdfExtractor().extract(b"%PDF-x")
    assert result.extracted_pages == (1,)
    args, kwargs = spawn.call_args
    assert args[0][1:3] == ["-I", "-m"]
    assert kwargs["env"] == {"LANG": "C.UTF-8"}
    assert kwargs["close_fds"] and kwargs["start_new_session"]
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert not kwargs.get("shell", False)
    assert child.communicate.call_args.kwargs["timeout"] == 15.0


def test_timeout_kills_and_reaps_child(process):
    child, _ = process
    child.communicate.side_effect = [subprocess.TimeoutExpired("parser", 0.1), (b"", None)]
    assert BoundedPdfExtractor().extract(b"%PDF-x").reason == "limit_exceeded"
    child.kill.assert_called_once()
    assert child.communicate.call_count == 2


def test_cancellation_kills_and_reaps_child(process):
    child, _ = process
    child.poll.return_value = None
    child.communicate.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        BoundedPdfExtractor().extract(b"%PDF-x")
    child.kill.assert_called_once()
    child.wait.assert_called_once()


@pytest.mark.parametrize(("returncode", "reason"), [(-9, "limit_exceeded"), (78, "unavailable"), (1, "limit_exceeded")])
def test_child_exit_is_allowlisted(process, returncode, reason):
    child, _ = process
    child.returncode = returncode
    assert BoundedPdfExtractor().extract(b"%PDF-x").reason == reason


@pytest.mark.parametrize("output", [b"not json", b'{"status":"complete"}', b'{"status":"failed","reason":"private"}'])
def test_invalid_child_output_is_not_exposed(process, output, caplog):
    child, _ = process
    child.communicate.return_value = output, None
    result = BoundedPdfExtractor().extract(b"%PDF-private-sentinel")
    assert result.reason == "unavailable"
    assert "private" not in result.model_dump_json() + caplog.text


def test_child_cannot_exceed_text_limits(process):
    assert BoundedPdfExtractor(ExtractionLimits(max_page_text_bytes=2)).extract(b"%PDF-x").reason == "unavailable"
    assert BoundedPdfExtractor(ExtractionLimits(max_text_bytes=2)).extract(b"%PDF-x").reason == "unavailable"


def test_spawn_failure_is_safe(process, caplog):
    _, spawn = process
    spawn.side_effect = OSError("synthetic-private-sentinel")
    result = BoundedPdfExtractor().extract(b"%PDF-x")
    assert result.reason == "unavailable"
    assert "sentinel" not in str(result) + caplog.text


@pytest.mark.parametrize("values", [
    {"max_bytes": 0}, {"max_pages": True}, {"memory_bytes": 1}, {"wall_seconds": 0},
    {"max_text_bytes": 9 * 1024 * 1024}, {"cpu_seconds": 31},
])
def test_limits_cannot_disable_protections(values):
    with pytest.raises(ValidationError):
        ExtractionLimits(**values)


@pytest.mark.parametrize("values", [
    {"status": "complete", "total_pages": 2, "pages": (ExtractedPage(page=1, text="synthetic"),)},
    {"status": "partial", "total_pages": 1, "pages": (ExtractedPage(page=1, text="synthetic"),)},
    {"status": "failed"},
    {"status": "failed", "reason": "invalid_pdf", "total_pages": 1,
     "pages": (ExtractedPage(page=2, text="synthetic"),)},
    {"status": "partial", "total_pages": 3,
     "pages": (ExtractedPage(page=1, text="synthetic"), ExtractedPage(page=1, text="synthetic"))},
])
def test_inconsistent_coverage_is_rejected(values):
    with pytest.raises(ValidationError):
        ExtractionResult(**values)


def test_sensitive_text_is_excluded_from_representations():
    page = ExtractedPage(page=1, text="synthetic-private-sentinel")
    result = ExtractionResult(status="complete", total_pages=1, pages=(page,))
    assert "sentinel" not in repr(page) + repr(result)
