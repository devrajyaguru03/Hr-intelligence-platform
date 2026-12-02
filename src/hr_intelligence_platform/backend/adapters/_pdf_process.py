"""Private parser executable. All input and output use bounded JSON/bytes, never pickle."""

from io import BytesIO
import logging
import sys

from ..domain.extraction import ExtractedPage, ExtractionLimits, ExtractionResult


def _restrict(limits: ExtractionLimits) -> None:
    import resource

    if sys.platform != "linux":
        raise OSError("Unsupported memory limiter")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (limits.memory_bytes, limits.memory_bytes))
    resource.setrlimit(resource.RLIMIT_CPU, (limits.cpu_seconds, limits.cpu_seconds))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    # Setting a limit must succeed before importing the parser or reading the PDF.
    if resource.getrlimit(resource.RLIMIT_AS)[1] != limits.memory_bytes:
        raise OSError("Memory limiter unavailable")


def _parse(pdf: bytes, limits: ExtractionLimits) -> ExtractionResult:
    from pypdf import Configuration, PdfReader, apply_configuration
    from pypdf.errors import LimitReachedError, PyPdfError

    pages: list[ExtractedPage] = []
    total = None
    size = 0
    try:
        stream_limit = limits.max_stream_bytes
        with apply_configuration(Configuration(
            maximum_declared_stream_length=stream_limit,
            array_based_stream_maximum_output_length=stream_limit,
            zlib_maximum_output_length=stream_limit,
            lzw_maximum_output_length=stream_limit,
            run_length_maximum_output_length=stream_limit,
            brotli_maximum_output_length=stream_limit,
            jbig2_maximum_output_length=stream_limit,
            image_maximum_buffer_size=stream_limit,
            stream_decoding_work_maximum_length=4 * stream_limit,
            page_tree_maximum_entries=4 * limits.max_pages,
            page_tree_maximum_page_entries=100 * limits.max_pages,
            jbig2dec_binary=None,
        )):
            reader = PdfReader(BytesIO(pdf), strict=True)
            if reader.is_encrypted:
                return ExtractionResult(status="failed", reason="encrypted")
            total = len(reader.pages)
            if total == 0:
                return ExtractionResult(status="failed", reason="invalid_pdf")
            if total > limits.max_pages:
                return ExtractionResult(status="failed", total_pages=total, reason="limit_exceeded")
            for number, page in enumerate(reader.pages, 1):
                text = page.extract_text(extraction_mode="plain")
                text_size = len(text.encode("utf-8"))
                if text_size > limits.max_page_text_bytes or size + text_size > limits.max_text_bytes:
                    return ExtractionResult(status="failed", total_pages=total,
                                            pages=tuple(pages), reason="limit_exceeded")
                size += text_size
                if text.strip():
                    pages.append(ExtractedPage(page=number, text=text))
    except (MemoryError, LimitReachedError, RecursionError):
        return ExtractionResult(status="failed", total_pages=total,
                                pages=tuple(pages), reason="limit_exceeded")
    except (PyPdfError, ValueError, TypeError, KeyError, IndexError, UnicodeError, OverflowError):
        return ExtractionResult(status="failed", total_pages=total,
                                pages=tuple(pages), reason="invalid_pdf")
    if not pages:
        return ExtractionResult(status="failed", total_pages=total, reason="image_only")
    return ExtractionResult(status="complete" if len(pages) == total else "partial",
                            total_pages=total, pages=tuple(pages))


def main() -> int:
    """Run one constrained extraction; return 78 if isolation could not be enabled."""
    # A parser's warning may contain source text. This child exports no diagnostics.
    logging.disable(logging.CRITICAL)
    try:
        limits = ExtractionLimits.model_validate_json(sys.stdin.buffer.readline(2048))
        _restrict(limits)
    except (OSError, ValueError, ImportError):
        return 78
    try:
        pdf = sys.stdin.buffer.read(limits.max_bytes + 1)
        if len(pdf) > limits.max_bytes:
            result = ExtractionResult(status="failed", reason="limit_exceeded")
        elif not pdf.startswith(b"%PDF-"):
            result = ExtractionResult(status="failed", reason="invalid_pdf")
        else:
            result = _parse(pdf, limits)
        sys.stdout.buffer.write(result.model_dump_json().encode("utf-8"))
        sys.stdout.buffer.flush()
    except MemoryError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
