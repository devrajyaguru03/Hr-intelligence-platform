"""Rebuild DEV-80's small synthetic PDF assets without external dependencies."""

from hashlib import sha256
from json import dumps, loads
from pathlib import Path
from secrets import token_urlsafe
from textwrap import wrap

from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject, DictionaryObject, NameObject, NumberObject,
)

from evals.fixtures import ROOT, Document, Manifest


def _stream(data: bytes) -> DecodedStreamObject:
    stream = DecodedStreamObject()
    stream.set_data(data)
    return stream


def _scan_image() -> DecodedStreamObject:
    # A tiny raster scan: pixels, rather than hidden extractable PDF text.
    glyphs = (
        ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
        ("01111", "10000", "10000", "10000", "10000", "10000", "01111"),
        ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
        ("10001", "11001", "11001", "10101", "10011", "10011", "10001"),
    )
    width, height = 240, 120
    pixels = bytearray([255] * width * height)
    for letter, glyph in enumerate(glyphs):
        for row, pattern in enumerate(glyph):
            for column, value in enumerate(pattern):
                if value == "1":
                    for dy in range(3):
                        for dx in range(3):
                            pixels[(12 + row * 3 + dy) * width + 12 + letter * 21 + column * 3 + dx] = 35
    for y in (55, 70, 85, 100):
        for x in range(12, 220):
            pixels[y * width + x] = 140
    image = _stream(bytes(pixels))
    image.update({NameObject("/Type"): NameObject("/XObject"),
                  NameObject("/Subtype"): NameObject("/Image"),
                  NameObject("/Width"): NumberObject(width),
                  NameObject("/Height"): NumberObject(height),
                  NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                  NameObject("/BitsPerComponent"): NumberObject(8)})
    return image


def _write_pdf(doc: Document, path: Path) -> None:
    if doc.kind == "malformed":
        path.write_bytes(b"%PDF-1.7\nSYNTHETIC deliberately truncated fixture\n")
        return
    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    for expected in doc.pages:
        page = writer.add_blank_page(width=612, height=792)
        if not expected.text:
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/XObject"): DictionaryObject({NameObject("/Scan"): writer._add_object(_scan_image())}),
            })
            content = b"q 480 0 0 240 60 400 cm /Scan Do Q"
        else:
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
            })
            lines = ["SYNTHETIC HR POLICY - NOT REAL HR DATA", "", *wrap(expected.text, width=76),
                     "", f"Page {expected.number}"]
            escaped = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in lines]
            content = ("BT /F1 12 Tf 18 TL 54 730 Td " +
                       " ".join(f"({line}) Tj T*" for line in escaped) + " ET").encode("ascii")
        page[NameObject("/Contents")] = writer._add_object(_stream(content))
    if doc.kind == "encrypted":
        # Discard the random unlock value. This is a rejection fixture, not a credential.
        writer.encrypt(token_urlsafe(32), algorithm="AES-256")
    writer.write(path)


def rebuild_pdfs(root: Path = ROOT) -> None:
    """Rebuild local assets and refresh manifest hashes; raise on invalid metadata.

    Encryption uses fresh randomness. Review PDF/hash diffs before accepting a revision.
    No source secrets, environment, network or real HR data are accessed.
    """
    manifest_path = root / "manifest.json"
    raw = loads(manifest_path.read_text(encoding="utf-8"))
    manifest = Manifest.model_validate(raw)
    for doc, record in zip(manifest.documents, raw["documents"], strict=True):
        path = (root / doc.asset).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError("Invalid fixture output path")
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_pdf(doc, path)
        record["sha256"] = sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(dumps(raw, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    rebuild_pdfs()
