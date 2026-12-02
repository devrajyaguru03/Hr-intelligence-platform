"""Incremental multipart parsing with hard limits before buffering file content."""

from uuid import UUID

from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header

from ..domain.errors import UnsupportedUpload, UploadTooLarge

MAX_MULTIPART_OVERHEAD = 64 * 1024


class _UploadParts:
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.pdf = bytearray()
        self.document = bytearray()
        self.headers: dict[bytes, bytes] = {}
        self.field = bytearray()
        self.value = bytearray()
        self.name = b""
        self.seen: set[bytes] = set()
        self.complete = False

    def part_begin(self) -> None:
        self.headers.clear()
        self.name = b""

    def header_field(self, data: bytes, start: int, end: int) -> None:
        self.field.extend(data[start:end])

    def header_value(self, data: bytes, start: int, end: int) -> None:
        self.value.extend(data[start:end])

    def header_end(self) -> None:
        field = bytes(self.field).lower()
        if field in self.headers:
            raise UnsupportedUpload()
        self.headers[field] = bytes(self.value)
        self.field.clear()
        self.value.clear()

    def headers_finished(self) -> None:
        disposition, options = parse_options_header(self.headers.get(b"content-disposition", b""))
        name = options.get(b"name", b"")
        if disposition != b"form-data" or name not in (b"file", b"document_id") or name in self.seen:
            raise UnsupportedUpload()
        if name == b"document_id" and b"filename" in options:
            raise UnsupportedUpload()
        self.name = name
        self.seen.add(name)

    def part_data(self, data: bytes, start: int, end: int) -> None:
        target = self.pdf if self.name == b"file" else self.document
        limit = self.max_bytes if self.name == b"file" else 36
        if len(target) + end - start > limit:
            if self.name == b"file":
                raise UploadTooLarge()
            raise UnsupportedUpload()
        target.extend(data[start:end])
        if self.name == b"file" and len(target) >= 5 and target[:5] != b"%PDF-":
            raise UnsupportedUpload()

    def end(self) -> None:
        self.complete = True


async def read_upload(request: Request, max_bytes: int) -> tuple[bytes, UUID | None]:
    """Read file/optional document_id only; raise 415/413 failures without private data.

    Client filenames/MIME labels grant no trust. The signature is checked here;
    structural validation belongs to the resource-limited ingestion worker.
    """
    media, options = parse_options_header(request.headers.get("content-type", ""))
    boundary = options.get(b"boundary", b"")
    if media != b"multipart/form-data" or not 1 <= len(boundary) <= 200:
        raise UnsupportedUpload()
    lengths = request.headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise UnsupportedUpload()
        if len(lengths[0]) > 20 or int(lengths[0]) > max_bytes + MAX_MULTIPART_OVERHEAD:
            raise UploadTooLarge()
    parts = _UploadParts(max_bytes)
    callbacks = {"on_" + name: getattr(parts, name) for name in (
        "part_begin", "header_field", "header_value", "header_end", "headers_finished", "part_data", "end",
    )}
    total = 0
    try:
        parser = MultipartParser(boundary, callbacks, max_header_count=8, max_header_size=4224)
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes + MAX_MULTIPART_OVERHEAD:
                raise UploadTooLarge()
            parser.write(chunk)
        parser.finalize()
    except MultipartParseError:
        raise UnsupportedUpload() from None
    if not parts.complete or b"file" not in parts.seen or not parts.pdf.startswith(b"%PDF-"):
        raise UnsupportedUpload()
    document_id = None
    if b"document_id" in parts.seen:
        try:
            document_id = UUID(parts.document.decode("ascii"))
        except (ValueError, UnicodeError):
            raise UnsupportedUpload() from None
    return bytes(parts.pdf), document_id
