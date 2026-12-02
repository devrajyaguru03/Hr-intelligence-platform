"""Deterministic page-local chunking for the Google embedding input contract."""

from ..domain.extraction import MAX_CHUNK_BYTES, MAX_CHUNK_TOKENS, ExtractionResult, TextChunk
from .ports import TextTokenizer

CHUNK_TOKENS = MAX_CHUNK_TOKENS
OVERLAP_TOKENS = 80
MAX_CHUNKS = 16384
CHUNKER_VERSION = "google-gemma3-600-80-2k-v1"


class PageChunker:
    """Split original page text using an injected, versioned tokenizer."""

    def __init__(self, tokenizer: TextTokenizer) -> None:
        """Inject the local tokenizer defining this index generation's boundaries."""
        self._tokenizer = tokenizer

    def chunks(self, result: ExtractionResult) -> tuple[TextChunk, ...]:
        """Return bounded chunks, or raise ValueError for failed/oversized inputs.

        Chunks target 600 tokens, overlap by 80 page tokens where progress permits,
        and can be shorter to respect the embedder's byte cap. No page is crossed.
        """
        if result.status == "failed":
            raise ValueError("Cannot chunk a failed extraction")
        if sum(len(page.text.encode("utf-8")) for page in result.pages) > 8 * 1024 * 1024:
            raise ValueError("Extraction text exceeds limits")
        chunks: list[TextChunk] = []
        for page in result.pages:
            ends = self._ends(page.text)
            start, ordinal = 0, 0
            while start < len(ends):
                begin = ends[start - 1] if start else 0
                end = min(start + CHUNK_TOKENS, len(ends))
                low, high = start + 1, end
                while low <= high:
                    middle = (low + high) // 2
                    if len(page.text[begin:ends[middle - 1]].encode("utf-8")) <= MAX_CHUNK_BYTES:
                        low = middle + 1
                    else:
                        high = middle - 1
                end = high
                while end > start:
                    text = page.text[begin:ends[end - 1]]
                    token_count = len(self._ends(text)) if text else 0
                    if text and token_count <= CHUNK_TOKENS:
                        break
                    end -= 1
                if end == start:
                    raise ValueError("Token cannot fit within chunk limits")
                if text.strip():
                    chunks.append(TextChunk(page=page.page, ordinal=ordinal, text=text,
                                            token_count=token_count))
                    ordinal += 1
                    if len(chunks) > MAX_CHUNKS:
                        raise ValueError("Chunk count exceeds limits")
                if end == len(ends):
                    break
                next_start = max(start + 1, end - OVERLAP_TOKENS)
                # Byte-fallback tokens can share a character boundary. Always advance
                # to a new source position rather than repeating a Unicode character.
                while next_start < end and ends[next_start - 1] <= begin:
                    next_start += 1
                start = next_start
        return tuple(chunks)

    def _ends(self, text: str) -> tuple[int, ...]:
        ends = self._tokenizer.ends(text)
        if (not isinstance(ends, tuple) or not ends or len(ends) > 4 * len(text)
                or any(type(end) is not int or end < 0 or end > len(text) for end in ends)
                or any(a > b for a, b in zip(ends, ends[1:])) or ends[-1] != len(text)):
            raise ValueError("Invalid tokenizer boundaries")
        return ends
