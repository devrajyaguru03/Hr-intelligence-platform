"""Real parser/tokenizer integration using synthetic PDFs and Linux resource limits."""

from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic
from unittest.mock import Mock

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
import pytest

from evals.fixtures import ROOT, load_fixtures
from hr_intelligence_platform.backend.adapters.pdf_extraction import BoundedPdfExtractor
from hr_intelligence_platform.backend.adapters.tokenization import GoogleTokenizer
from hr_intelligence_platform.backend.application.chunking import PageChunker
from hr_intelligence_platform.backend.domain.extraction import ExtractedPage, ExtractionLimits, ExtractionResult

pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    sys.platform != "linux", reason="Run in the approved Linux test container for kernel-enforced limits",
)]


@pytest.mark.parametrize("doc", load_fixtures().manifest.documents, ids=lambda doc: doc.asset)
def test_synthetic_corpus_preserves_text_outcomes_and_page_coverage(doc, caplog):
    result = BoundedPdfExtractor().extract((ROOT / doc.asset).read_bytes())
    if doc.kind in ("malformed", "encrypted", "image_only"):
        expected = {"malformed": "invalid_pdf", "encrypted": "encrypted", "image_only": "image_only"}[doc.kind]
        assert result.status == "failed" and result.reason == expected
        return
    assert result.status == ("complete" if len(doc.extracted_pages) == len(doc.pages) else "partial")
    assert result.total_pages == len(doc.pages)
    assert result.extracted_pages == doc.extracted_pages
    for actual in result.pages:
        assert doc.pages[actual.page - 1].text in " ".join(actual.text.split())
        assert actual.text not in caplog.text


def _searchable_pdf() -> bytes:
    data = load_fixtures().manifest
    doc = next(doc for doc in data.documents if doc.kind not in ("malformed", "encrypted", "image_only")
               and len(doc.pages) > 1)
    return (ROOT / doc.asset).read_bytes()


@pytest.mark.parametrize("limits", [
    ExtractionLimits(max_pages=1), ExtractionLimits(max_page_text_bytes=8),
    ExtractionLimits(max_text_bytes=8), ExtractionLimits(max_stream_bytes=32),
    ExtractionLimits(wall_seconds=0.001),
])
def test_real_parser_enforces_configured_limits(limits):
    before = monotonic()
    result = BoundedPdfExtractor(limits).extract(_searchable_pdf())
    assert result.status == "failed" and result.reason == "limit_exceeded"
    assert monotonic() - before < 5


def test_compressed_stream_bomb_is_bounded():
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({
        NameObject("/F1"): DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                           NameObject("/Subtype"): NameObject("/Type1"),
                                           NameObject("/BaseFont"): NameObject("/Helvetica")}),
    })})
    stream = DecodedStreamObject()
    stream.set_data(b"q Q\n" * 100000)
    page[NameObject("/Contents")] = writer._add_object(stream.flate_encode())
    buffer = BytesIO()
    writer.write(buffer)
    assert len(buffer.getvalue()) < 4096
    result = BoundedPdfExtractor(ExtractionLimits(max_stream_bytes=4096)).extract(buffer.getvalue())
    assert result.reason == "limit_exceeded"


def test_zero_page_pdf_is_invalid():
    buffer = BytesIO()
    PdfWriter().write(buffer)
    assert BoundedPdfExtractor().extract(buffer.getvalue()).reason == "invalid_pdf"


def test_text_limit_reports_prior_coverage_but_prevents_chunking():
    pdf = _searchable_pdf()
    complete = BoundedPdfExtractor().extract(pdf)
    first_bytes = len(complete.pages[0].text.encode("utf-8"))
    result = BoundedPdfExtractor(ExtractionLimits(max_text_bytes=first_bytes)).extract(pdf)
    assert result.reason == "limit_exceeded"
    assert result.total_pages == complete.total_pages
    assert result.extracted_pages == (1,)
    with pytest.raises(ValueError, match="failed extraction"):
        PageChunker(Mock()).chunks(result)


def test_kernel_enforces_memory_and_cpu_limits():
    memory = """
from hr_intelligence_platform.backend.adapters._pdf_process import _restrict
from hr_intelligence_platform.backend.domain.extraction import ExtractionLimits
_restrict(ExtractionLimits(memory_bytes=64*1024*1024, cpu_seconds=1))
try:
    data = bytearray(128*1024*1024)
except MemoryError:
    print('bounded')
"""
    result = subprocess.run([sys.executable, "-I", "-c", memory], capture_output=True, timeout=5)
    assert result.returncode == 0 and result.stdout.strip() == b"bounded"
    cpu = memory.split("try:")[0] + "while True: pass\n"
    result = subprocess.run([sys.executable, "-I", "-c", cpu], capture_output=True, timeout=5)
    assert result.returncode == -9


def test_google_vocabulary_preserves_unicode_and_embedding_byte_contract():
    asset = os.getenv("HR_TEST_TOKENIZER_PATH")
    if not asset:
        pytest.fail("Provision the checksum-pinned Google tokenizer and set HR_TEST_TOKENIZER_PATH")
    tokenizer = GoogleTokenizer(Path(asset))
    for text in ("policy leave benefit " * 1000, "🌻नमस्ते 中文 " * 1000,
                 "synthetic\n\n  spacing\tand trailing  "):
        result = ExtractionResult(status="complete", total_pages=1,
                                  pages=(ExtractedPage(page=1, text=text),))
        chunks = PageChunker(tokenizer).chunks(result)
        assert chunks and chunks == PageChunker(tokenizer).chunks(result)
        assert all(c.text in text and len(c.text.encode()) <= 2048
                   and len(tokenizer.ends(c.text)) == c.token_count <= 600 for c in chunks)
        ends = tokenizer.ends(text)
        assert ends[-1] == len(text)
        assert chunks[-1].text.endswith(text[-20:])
    unique = " ".join(f"policy-section-{number:06d}" for number in range(1000))
    result = ExtractionResult(status="complete", total_pages=1,
                              pages=(ExtractedPage(page=1, text=unique),))
    covered = 0
    last_start = -1
    for chunk in PageChunker(tokenizer).chunks(result):
        start = unique.find(chunk.text)
        assert last_start < start <= covered
        covered = start + len(chunk.text)
        last_start = start
    assert covered == len(unique)


def test_real_extraction_to_google_chunks_preserves_citations():
    asset = os.getenv("HR_TEST_TOKENIZER_PATH")
    if not asset:
        pytest.fail("Missing provisioned Google tokenizer")
    result = BoundedPdfExtractor().extract(_searchable_pdf())
    chunks = PageChunker(GoogleTokenizer(Path(asset))).chunks(result)
    assert {chunk.page for chunk in chunks} == set(result.extracted_pages)
    for page in result.pages:
        page_chunks = [chunk for chunk in chunks if chunk.page == page.page]
        assert [c.ordinal for c in page_chunks] == list(range(len(page_chunks)))
        assert all(chunk.text in page.text for chunk in page_chunks)
