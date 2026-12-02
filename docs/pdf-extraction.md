# Bounded PDF extraction and chunking (DEV-88)

This slice provides `PdfExtractor` and `TextTokenizer` ports, a Linux
`BoundedPdfExtractor`, an offline `GoogleTokenizer`, and a `PageChunker`.
The existing `GoogleEmbedder` continues to generate `gemini-embedding-001`
vectors with the configured dimensions. No model provider is changed, no
schema migration is needed, and no Google API is called during extraction
or chunking. `sentencepiece==0.2.3` is the new locked runtime dependency.

## Local tokenizer setup

Provision Google's public vocabulary once during deployment, before accepting
documents. It is the Gemma 3 vocabulary referenced by Google's Gen AI SDK:

```sh
curl --fail --location --max-time 30 \
  --output /tmp/hr-gemma3.model \
  https://raw.githubusercontent.com/google/gemma_pytorch/014acb7ac4563a5f77c76d7ff98f31b568c16508/tokenizer/gemma3_cleaned_262144_v2.spiece.model
```

For production, provision the same asset into a read-only deployment directory.
Pass its operator-controlled path to `GoogleTokenizer`; never accept that path
from a client, a PDF, or a model. The loader bounds the file read and checks
SHA-256 `1299c11d7cf632ef3b4e11937501358ada021bbdf7c47638d13c0ee982f2e79c`
before native parsing. Missing or altered models fail clearly. Runtime loading
does not download anything and does not need a provider key.

Google's local tokenizer does not list `gemini-embedding-001` as a supported
model. This vocabulary defines a reproducible **chunking convention**, not an
assertion that its counts exactly match the embedding model's internal tokens.
See the [Google SDK tokenizer mapping](https://github.com/googleapis/python-genai/blob/main/google/genai/_local_tokenizer_loader.py).
The index profile must use `CHUNKER_VERSION`:
`google-gemma3-600-80-2k-v1`. Changing the tokenizer, its vocabulary or chunking
rules requires a new profile and reindexing; do not reuse previous staged data.

## Limits and outcomes

`ExtractionLimits` validates configuration and prevents disabling protections.
Defaults are 10 MiB input, 200 pages, 256 KiB UTF-8 text per page, 4 MiB total
text, 8 MiB decoded streams, 512 MiB process address space, 10 CPU seconds,
and 15 seconds wall time. Operators may lower these or raise them only within
the contract's hard caps. The page tree and stream decoding also have bounded
parser work budgets. Memory limits apply before importing pypdf or reading PDF
bytes; CPU limits include parser initialization. Core dumps are disabled.

Each call starts a fresh interpreter with an explicit credential-free environment,
closed inherited file descriptors, and no shell. The fixed child command accepts
a configuration header and PDF bytes over stdin. JSON output contains only typed
results; no pickle is used. The parent enforces a deadline, kills and reaps overdue
work, validates returned data, and maps abnormal exits to allowlisted outcomes.
Parser stderr is discarded and parser logging is disabled to prevent document
contents from entering logs. The parser does not execute PDF actions or OCR.

Linux is required for kernel-enforced address-space and CPU limits. Native macOS
and Windows return `unavailable`; use Linux containers there. This deliberately
fails closed instead of silently performing unbounded extraction. Run production
workers as a non-root identity with minimal filesystem and network access: a
resource-limited process is not a general-purpose security sandbox.

| Result | Meaning |
| --- | --- |
| `complete` | Every page yielded nonblank text. |
| `partial` | At least one page yielded text and at least one yielded none. |
| `failed / encrypted` | Encrypted PDFs are rejected, including ones with empty passwords. |
| `failed / invalid_pdf` | Invalid signature, malformed structure, unreadable text, or zero pages. |
| `failed / image_only` | No page yielded searchable text; blank and scanned documents are unsupported. |
| `failed / limit_exceeded` | Input, page, stream, text, CPU, memory or wall-time budget was exceeded. |
| `failed / unavailable` | Required isolation, interpreter, or result protocol was unavailable. |

`total_pages` is present once known. `pages` contains the text-bearing pages,
and `extracted_pages` exposes their original one-based page numbers. A normal
failure can preserve earlier extracted pages for coverage reporting, but failed
results cannot be chunked or published. A killed process cannot report reliable
coverage, so it returns no invented page counts. A mixed scan/text PDF is partial;
there is no claim that an image-only page has been read.

## Connection to the ingestion workflow

```python
from pathlib import Path

from hr_intelligence_platform.backend.adapters.pdf_extraction import BoundedPdfExtractor
from hr_intelligence_platform.backend.adapters.tokenization import GoogleTokenizer
from hr_intelligence_platform.backend.application.chunking import CHUNKER_VERSION, PageChunker

extractor = BoundedPdfExtractor()
chunker = PageChunker(GoogleTokenizer(Path("/tmp/hr-gemma3.model")))
# pdf_bytes must come from an authorized, current leased read.
result = extractor.extract(pdf_bytes)
if result.status != "failed":
    chunks = chunker.chunks(result)
```

The future DEV-89 workflow must inject these capabilities, record coverage,
renew the lease independently, then call the existing Google embedder outside a
database transaction. Pass a profile using `CHUNKER_VERSION`, batch texts within
the existing 8 KiB combined limit, attach vectors to `IndexedChunk`, and use the
fenced stage/publish operations. This issue does not add that orchestration,
source-byte access, status persistence, or a runnable worker loop.

Chunks stay within a page, retain original text substrings (including Unicode
and whitespace), and have zero-based ordinals which restart on each page.
They target 600 vocabulary tokens with 80 page-token overlap. The embedder's
existing 2 KiB cap can shorten a chunk. Standalone chunk counts are checked again
because tokenization can change at a substring boundary. If fewer than 81 tokens
fit, overlap is reduced to guarantee forward progress; Unicode byte-fallback
tokens are never used to cut a character. At most 16,384 chunks are returned.
An indivisible token that exceeds the byte cap fails instead of being truncated.

Source authorization and auditing remain the caller's responsibility: this
capability accepts already-authorized bytes and never reads the database or a
client-supplied path. Tenant, principal, credentials and lease tokens are absent
from its contracts. The existing database access-control regressions must remain
green. Do not log, trace, or share-cache its text-bearing return values.

## Verification

Run the kernel-limit tests on Linux with the pinned vocabulary provisioned:

```sh
uv sync --locked --dev
uv run --locked pytest -q tests/unit
HR_TEST_TOKENIZER_PATH=/tmp/hr-gemma3.model uv run --locked pytest -q tests/integration/test_pdf_extraction.py
```

Use an explicitly approved disposable PostgreSQL server with the test-role
configuration described in [job leasing](job-leasing.md) to run all integration
and regression tests. No `.env` file or real HR data is needed. Full verification
on Linux also requires `HR_TEST_TOKENIZER_PATH` so the real tokenizer tests cannot
silently skip. Native unsupported-host tests do not substitute for kernel tests.

No eval needed because DEV-88 adds deterministic extraction and chunking rather
than prompts, routing, retrieval ranking or answer generation. Tokenization and
source preservation are tested in Python. Retrieval-quality evals must run when
the indexing/retrieval workflow begins using this chunker.

## Verification evidence — 2026-12-02

Tests used synthetic PDFs, the checksum-pinned Google vocabulary, and generated
private credentials in a disposable PostgreSQL 17 + pgvector container. No `.env`
file, real HR data or paid model call was used. The Linux test container mounted
only source, tests, fixtures, migrations and database setup files; it did not
mount local secret files. No runtime database or API contract changed.

| Check | Result |
| --- | --- |
| Unit: `uv run --locked --no-sync pytest -q tests/unit` on macOS/Python 3.15 | 380 passed |
| Real extraction: `uv run --locked --no-sync pytest -q tests/integration/test_pdf_extraction.py` on Linux/Python 3.14 | 19 passed |
| Integration: `uv run --locked --no-sync pytest -q -m integration` on Linux/Python 3.14 | 177 passed, 424 deselected |
| Regression: `uv run --locked --no-sync pytest -q` on Linux/Python 3.14 | 601 passed |
| `uv pip check` | Passed |
| `git diff --check` | Passed |

Final test runs had zero failures and zero skipped tests; 17 existing LangSmith
deprecation warnings remain. Linux verification includes actual memory allocation
failure under RLIMIT_AS, CPU termination under RLIMIT_CPU, wall-time termination,
and a compressed content-stream bomb. The complete regression includes health,
connectors, cross-tenant/revoked access and leased job behavior.

The first Linux/Python 3.15 test-image installation failed while building the
existing `zstandard==0.25.0` dependency. No dependency was changed to bypass it;
the supported Python 3.14 image installed the lockfile successfully. A separate
follow-up should verify the Linux/Python 3.15 build environment. No linter or type
checker is configured, and none was added.
