"""Launch a bounded Linux parser without inheriting credentials or using a shell."""

import subprocess
import sys

from pydantic import ValidationError

from ..domain.extraction import ExtractionLimits, ExtractionResult


class BoundedPdfExtractor:
    """Own one isolated parser process per extraction; unsupported hosts fail closed."""

    def __init__(self, limits: ExtractionLimits | None = None) -> None:
        """Use validated operator limits or the default pilot processing budget."""
        self._limits = limits if limits is not None else ExtractionLimits()

    def extract(self, pdf: bytes) -> ExtractionResult:
        """Return text/coverage or a safe failure code, terminating overdue work.

        Linux RLIMIT_AS and RLIMIT_CPU are required. Other platforms return
        unavailable rather than silently parsing without enforced memory limits.
        The caller must authorize reading PDF bytes before invoking this adapter.
        """
        if not isinstance(pdf, bytes) or not pdf or not pdf.startswith(b"%PDF-"):
            return ExtractionResult(status="failed", reason="invalid_pdf")
        if len(pdf) > self._limits.max_bytes:
            return ExtractionResult(status="failed", reason="limit_exceeded")
        if sys.platform != "linux":
            return ExtractionResult(status="failed", reason="unavailable")
        request = self._limits.model_dump_json().encode("ascii") + b"\n" + pdf
        try:
            with subprocess.Popen(
                [sys.executable, "-I", "-m",
                 "hr_intelligence_platform.backend.adapters._pdf_process"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={"LANG": "C.UTF-8"}, close_fds=True, start_new_session=True,
            ) as process:
                try:
                    output, _ = process.communicate(request, timeout=self._limits.wall_seconds)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                    return ExtractionResult(status="failed", reason="limit_exceeded")
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                if process.returncode == 78:
                    return ExtractionResult(status="failed", reason="unavailable")
                if process.returncode != 0:
                    return ExtractionResult(status="failed", reason="limit_exceeded")
        except OSError:
            return ExtractionResult(status="failed", reason="unavailable")
        try:
            # JSON can escape every source character to six ASCII bytes.
            if len(output) > 6 * self._limits.max_text_bytes + 65536:
                raise ValueError
            result = ExtractionResult.model_validate_json(output)
            if (result.total_pages is not None and result.total_pages > self._limits.max_pages
                    and result.reason != "limit_exceeded"):
                raise ValueError
            sizes = [len(page.text.encode("utf-8")) for page in result.pages]
            if sum(sizes) > self._limits.max_text_bytes or any(
                size > self._limits.max_page_text_bytes for size in sizes
            ):
                raise ValueError
            return result
        except (ValueError, ValidationError):
            return ExtractionResult(status="failed", reason="unavailable")
