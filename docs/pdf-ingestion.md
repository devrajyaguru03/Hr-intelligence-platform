# Resumable PDF ingestion (DEV-89)

The worker now connects the existing PDF extractor, page-local chunker, Google
embedder and fenced job store through a LangGraph workflow:

```text
claim → extract → record coverage → chunk → read cache → embed missing text
                                               ↑                  ↓
                                               └── next batch ← stage
                                                                  ↓
                                                        publish after last batch
```

PostgreSQL jobs, chunks and embedding entries are the durable progress record.
There is no persistent LangGraph checkpoint containing PDF text or credentials.
Each retry reads and deterministically chunks the immutable PDF again, then
reuses vectors committed by earlier batches. A crash after staging but before
publication is safe: the next attempt reuses the cache and upserts the same
version/page/ordinal positions without changing their chunk IDs. A failed
provider batch is retried as a whole; a partial/malformed provider response is
never accepted. Earlier successful batches remain available.

## Deployment and one-job command

Apply all eight migrations as the separate non-bypass `hr_migrator` deployment
identity before deploying the API/worker. Readiness now requires revision 8.
Migration 0007 adds three narrowly granted routines, not new runtime table-write
privileges. Do not edit previously applied migrations or immutable profiles.

DEV-90 adds the separate [retention cleanup command](retention.md), its explicit
operator policy, and publication concurrency verification. It makes no paid
model calls and does not run automatically during ingestion.

Use Linux for the resource-limited parser. Provision the checksum-pinned
tokenizer described in [PDF extraction](pdf-extraction.md) into a read-only
deployment directory. Supply the following configuration through the deployment
environment/secret manager:

- `HR_MODELS_ENABLED=1` enables the existing Google embedding adapter.
- `HR_TOKENIZER_PATH` identifies the operator-provisioned local tokenizer.
- `HR_EMBEDDING_DIMENSIONS` is 768 (default) or 1536 and must match queued profiles.
- `INGEST_DATABASE_URL` uses only the ingestion runtime login.
- `GOOGLE_API_KEY` is the existing process secret; never put its value in a command,
  repository file, error report or log.

Process one claimable job:

```sh
uv run --locked python -m hr_intelligence_platform.backend.worker
```

This command can call the paid embedding provider when uncached text exists.
Obtain owner approval before running it on HR data or as a paid verification run.
All automated verification uses synthetic data and a fake embedder.

The command emits only `idle`, `complete`, `failed`, `retry` or `lease_lost` as a
content-free outcome. Configuration/provider failures that cannot be recorded
return a nonzero exit status and a generic diagnostic. A supervisor may invoke
the one-job entry point repeatedly with a bounded idle delay; an always-running
polling service and its deployment are outside this issue. One idle result may
mean queue cleanup occurred; it does not guarantee there is no future work.
`retry` means a retryable failure was recorded; the database's fifth-attempt
limit can make that failure terminal. Use the authorized job-status API for the
authoritative state.

## Profiles, cache and batches

New API uploads now use the actual `CHUNKER_VERSION`,
`google-gemma3-600-80-2k-v1`. A profile is the immutable tuple of model ID,
dimensions and chunker version, scoped to a tenant. The existing submission
routine creates a distinct profile/version when any of those values changes.
The worker refuses to reinterpret an older chunker profile. Re-submit the PDF
through the authorized upload API to obtain a current profile; do not relabel
old staged chunks. A configured embedder that does not support the queued
model/dimension fails safely through the existing bounded retry policy.

Cache keys are `(tenant, profile, SHA-256(exact UTF-8 provider input))`. The
canonical input preserves source case, Unicode and whitespace; no lossy text
normalization is applied. This matches the existing database's hash convention.
`IndexedChunk` now preserves that same text, so the vector, cache key and cited
source substring remain consistent. Old trimmed cache entries simply miss when
the actual source differs. Cache hits never authorize source-document reads.

Each provider batch contains at most 16 unique texts and 8 KiB of UTF-8 input;
each chunk is already limited to 2 KiB. The worker also respects the configured
embedder batch count (the injected `process_next` default is four). Duplicate
texts within a batch are embedded once and linked to each page position. Cache
reads finish before a provider call begins. Vector count, dimension, numeric
type, finiteness and nonzero values are checked before staging. Each successful
batch commits its cache entries and stable chunk upserts together.

## Leases, security and failure handling

An independent heartbeat renews the database-issued lease every 20 seconds,
including while parsing or embedding runs. Renewal failure stops subsequent
steps. Every source/cache read, coverage update, stage and publication uses the
current lease and rechecks tenant, principal, live write ACL, document deletion,
latest requested version, token and expiry. Revocation during a provider call
prevents its results being staged or published. A stale worker does not mark
the new worker's job failed. No database connection or transaction spans a
parser/provider call.

Permanent parser errors record the existing allowlisted reason; unavailable
isolation/providers use the existing five-attempt backoff policy. Actual page
coverage is stored before chunking, including partial or failed extraction.
Publication uses the existing atomic count/version checks. Failed replacement
work leaves the previously active version readable. Database unavailability can
prevent recording a failure; in that case lease expiry enables later recovery.

New SQL routines have a fixed `pg_catalog` search path, no PUBLIC execution,
forced row security and only ingestion-role execution grants. Values are bound
as parameters. Audit events contain job/version identifiers and pseudonymous
principal references, never text, PDF bytes, vectors or lease tokens. Parser
isolation and production database TLS checks remain enforced by existing adapters.

Graph tracing is explicitly disabled, even when process-wide LangSmith tracing
is enabled: default graph exporters could capture text-bearing state. The
existing database audits remain the content-free operational record. A future
metadata-only graph exporter must be separately reviewed before enabling it.
The graph state has no lease token, database connection or credentials.

## Verification

With the approved isolated database/login configuration from
[database authorization](database-authorization.md), run on Linux with the pinned
tokenizer provisioned as `HR_TEST_TOKENIZER_PATH`:

```sh
uv run --locked pytest -q tests/unit
uv run --locked pytest -q -m integration
uv run --locked pytest -q
```

Focused coverage is in `tests/unit/test_pdf_ingestion.py`,
`tests/unit/test_job_store.py` and `tests/integration/test_ingestion_pipeline.py`.
It includes partial provider failure, crash/reclaim, stable upserts, cache
isolation, profile changes, independent renewal, revocation during embedding,
invalid vectors/keys/coverage, private errors and a real PDF/parser/tokenizer/DB
flow. An integration assertion checks PostgreSQL has no ingestion transaction
open during the fake provider call. Paid model calls are not part of these tests.

No eval needed because this issue adds deterministic orchestration, cache reuse
and persistence without changing the embedding model, prompts, routing,
retrieval ranking or answer generation. Retrieval-quality evaluation remains a
gate when the retrieval slice begins consuming this index.

## Verification evidence — 2026-12-02

Verification used generated private credentials on a fresh, loopback-only
PostgreSQL 17 + pgvector container. Migrations ran as the actual non-bypass
`hr_migrator`, and authorization checks used the actual runtime logins. Linux
verification used Python 3.14 and the pinned Google tokenizer; native unit tests
used macOS/Python 3.15. No `.env` file, real HR data or paid model call was used.

| Check | Result |
| --- | --- |
| Unit: `uv run --locked --no-sync pytest -q tests/unit` | 427 passed |
| Integration: `uv run --locked --no-sync pytest -q -m integration` | 200 passed, 471 deselected |
| Full regression: `uv run --locked --no-sync pytest -q` | 671 passed |
| `uv pip check` | Passed |
| `git diff --check` | Passed |

Final suites had zero failed or skipped tests, including `/health`, connector,
authorization and Linux parser-limit regressions. The existing 17 upstream
LangSmith deprecation warnings remain. No dependencies changed. No linter or
type checker is configured; none was added. The disposable database container
and generated test credentials were removed after verification.
