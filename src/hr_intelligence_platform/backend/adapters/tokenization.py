"""Offline Google Gemma tokenization with a pinned vocabulary checksum."""

from hashlib import sha256
from pathlib import Path

from sentencepiece import SentencePieceProcessor

TOKENIZER_URL = (
    "https://raw.githubusercontent.com/google/gemma_pytorch/"
    "014acb7ac4563a5f77c76d7ff98f31b568c16508/tokenizer/gemma3_cleaned_262144_v2.spiece.model"
)
TOKENIZER_SHA256 = "1299c11d7cf632ef3b4e11937501358ada021bbdf7c47638d13c0ee982f2e79c"
MAX_MODEL_BYTES = 16 * 1024 * 1024


class GoogleTokenizer:
    """Use Google's published Gemma vocabulary as the chunking convention.

    This is not an exact tokenizer for gemini-embedding-001. The separate Google
    embedding adapter remains responsible for generating vectors for that model.
    """

    def __init__(self, model_path: Path) -> None:
        """Load an operator-provisioned local model; raise ValueError on failure.

        Never downloads assets or reads environment settings. Only an artifact
        with the reviewed checksum is accepted before native parsing occurs.
        """
        try:
            with model_path.open("rb") as stream:
                model = stream.read(MAX_MODEL_BYTES + 1)
            if len(model) > MAX_MODEL_BYTES or sha256(model).hexdigest() != TOKENIZER_SHA256:
                raise ValueError
            self._processor = SentencePieceProcessor(model_proto=model)
        except (OSError, ValueError, RuntimeError):
            raise ValueError("Google tokenizer asset unavailable or invalid") from None

    def ends(self, text: str) -> tuple[int, ...]:
        """Return source character ends, or raise ValueError without text diagnostics."""
        if not isinstance(text, str) or not text or len(text) > 1024 * 1024:
            raise ValueError("Invalid tokenizer input")
        try:
            encoded = self._processor.encode(text, return_type="offset_mapping")
            return tuple(end for _, end in encoded["offsets"])
        except (ValueError, RuntimeError, UnicodeError):
            raise ValueError("Tokenization failed") from None
