"""Integrate the checked-in corpus with pypdf; no DB or external services."""

from pathlib import Path
from shutil import copytree

import pytest
from pypdf import PdfReader
from pypdf.errors import FileNotDecryptedError, PdfReadError

from evals.build_fixture_pdfs import rebuild_pdfs
from evals.fixtures import ROOT, load_fixtures


@pytest.mark.parametrize("doc", load_fixtures().manifest.documents, ids=lambda doc: doc.asset)
def test_real_pdf_content_and_expected_failure_modes(doc) -> None:
    path = ROOT / doc.asset
    assert path.read_bytes().startswith(b"%PDF-")
    assert path.stat().st_size < 10 * 1024 * 1024
    if doc.kind == "malformed":
        with pytest.raises(PdfReadError):
            PdfReader(path, strict=True)
        return
    reader = PdfReader(path, strict=True)
    if doc.kind == "encrypted":
        assert reader.is_encrypted
        assert reader.decrypt("") == 0
        with pytest.raises(FileNotDecryptedError):
            list(reader.pages)
        return
    assert not reader.is_encrypted
    assert len(reader.pages) == len(doc.pages)
    extracted = []
    for number, (page, expected) in enumerate(zip(reader.pages, doc.pages, strict=True), 1):
        text = " ".join(page.extract_text().split())
        if expected.text:
            assert expected.text in text
            extracted.append(number)
        else:
            assert text == ""
            # A blank page is not an image-only scan: require a real raster XObject.
            images = page["/Resources"]["/XObject"]
            assert any(obj.get_object()["/Subtype"] == "/Image" for obj in images.values())
    assert tuple(extracted) == doc.extracted_pages


def test_regeneration_preserves_content_and_updates_integrity(tmp_path: Path) -> None:
    root = copytree(ROOT, tmp_path / "corpus")
    before = load_fixtures(root=root)
    rebuild_pdfs(root)
    after = load_fixtures(root=root)
    assert before.selected == after.selected
    assert load_fixtures("held_out", root=root).selected.split == "held_out"
    for old, new in zip(before.manifest.documents, after.manifest.documents, strict=True):
        assert old.model_dump(exclude={"sha256"}) == new.model_dump(exclude={"sha256"})
        if old.kind != "encrypted":
            assert old.sha256 == new.sha256
        else:
            assert old.sha256 != new.sha256
            assert PdfReader(root / new.asset).is_encrypted
