# Job leasing and recovery (DEV-87)

Apply all six migrations with the separate non-superuser, non-bypass
`hr_migrator` deployment login before running this release. `/ready` now requires
revision 6. Runtime workers use only `INGEST_DATABASE_URL` with `hr_ingest`.
Do not run migrations with a worker login or transfer routine ownership to an
administrator. No dependency was added.

## Worker integration

The worker entry point provides `postgres_worker_dependencies(connector,
embedder)`. Pass a factory calling this helper to the existing `worker_resources`
context manager. It composes `PostgresJobStore` with the supplied embedder inside
the ingestion pool lifetime. Configured model resources still replace the
embedder through the existing lifecycle. This slice provides durable job
operations, not a polling daemon, PDF parser or LangGraph ingestion workflow;
DEV-89 will orchestrate those operations.

`JobStore.claim()` returns a database-issued `Lease`, or `None` when no work is
currently claimable. A claim can also clean up obsolete or expired jobs without
returning work. Poll again with a bounded idle delay in the future worker loop.
At most 32 cleanup candidates are examined in one claim transaction. Each claim
uses `FOR UPDATE SKIP LOCKED`, so workers skip a row another claimant has locked.
The lease lasts 60 seconds; the workflow should call `renew(lease)` approximately
every 20 seconds while processing. Renewal returns the updated expiry and keeps
the token. Use an independently scheduled heartbeat for operations that could
outlast that interval. No heartbeat scheduler is introduced before the workflow.

All time decisions use PostgreSQL wall-clock time. Every mutation locks the job,
current write ACL and document, then rechecks token, uploader scope, expiry,
soft deletion and latest requested version. `LeaseLost` means stop processing;
never renew, stage, publish or fail using that obsolete authority. A new claim
always issues a fresh random token. Treat the token as a secret: do not log it,
put it in graph state or return it from an API. Job table token columns are not
readable by either the application or ingestion runtime login.

For source reads, a trusted adapter must use a short connector transaction under
the returned tenant/principal and bind `app.lease_token` transaction-locally with
a parameterized `set_config` call. Row policies require the matching live lease
for documents, source bytes, versions, jobs, chunks and referenced profiles/cache.
Missing, malformed, expired or foreign tokens return no rows. Do not hold a
transaction or connection while calling an embedding or chat provider.

## Retries, staging and publication

A job gets at most five processing attempts. Explicit retryable failure and a
crashed worker's expired lease move the job to `retry`, clear its token and
schedule the next attempt after `min(300, 5 * 2**attempt)` seconds. A normal
five-attempt sequence waits 10, 20, 40 and 80 seconds between attempts. These
limits are server-controlled constants; workers cannot supply their own expiry,
attempt count or backoff. The fifth failed or expired attempt becomes terminal.
A crashed worker records `unavailable`; an explicit failure uses one of
`encrypted`, `image_only`, `invalid_pdf`, `limit_exceeded`, `unavailable`.
Permanent parsing failures should set `retryable=False`.

Superseded, deleted or write-revoked candidates become `superseded` during queue
cleanup. They cannot publish, and existing active content is not replaced.
An application status read continues to map internal `retry` to public `queued`.
Only a terminal failed job exposes its allowlisted reason.

`stage()` accepts 1–128 immutable validated chunks per call. The database checks
text limits, page/ordinal, numeric vectors and profile dimensions. Chunks are
upserted by version/page/ordinal, and embeddings deduplicate by tenant, text hash
and indexing profile. A bad batch rolls back in full. Staged data survives retries
for deterministic resumption; a changed chunking implementation must use a new
profile revision. Runtime logins have no direct staging-table write grants.

`publish()` requires a positive expected chunk count matching the staged count,
a current lease and the latest requested version. It updates expected count,
active version and job completion in one transaction. Only one competing
publication succeeds; another sees `LeaseLost`. Failed replacement work leaves
the previous active version readable. Extraction coverage is not inferred from
chunk count: the future extraction workflow must record actual page coverage.

## Security and operations

Claim discovery uses owner-only cross-tenant SELECT policies under forced RLS.
Only the reviewed routines can exercise those reads on behalf of `hr_ingest`;
the runtime role gains no bypass privilege. ACL predicates explicitly recheck
principal, permission and revocation, including inside existing upload routines.
The claim routine has a fixed `pg_catalog` search path and no identity arguments.
`lock_lease` is private even to runtime workers. PUBLIC, retrieval, reporting and
application logins cannot claim or mutate jobs. Existing application upload and
status access remains separately authorized.

Claims and adapter operations append content-free access events. Rejected leases
roll back the operation and append a denied-access event separately. Audits store
job/version identifiers and the pseudonymous principal, never tokens, text,
vectors or database diagnostics. Audit failure blocks the operation. Errors
become `LeaseLost` or generic `ProviderUnavailable`, without driver details.

Monitor queue age, retry counts and terminal `unavailable` outcomes when the
worker daemon ships. A stopped worker needs no manual lease reset: resume
claiming, let expired leases enter backoff, and retry when due. Never edit lease
tokens or mark jobs complete manually. Investigate permanent failure codes before
submitting replacement content. Production migration and daemon rollout remain
operator responsibilities.

## Verification

Use an explicitly approved isolated PostgreSQL 17 server with pgvector and
private test-role settings from [database authorization](database-authorization.md).
The tests create disposable databases and use synthetic content only.

```sh
uv run --locked pytest -q tests/unit
uv run --locked pytest -q tests/integration/test_jobs.py
uv run --locked pytest -q -m integration
uv run --locked pytest -q
```

Coverage includes concurrent claims/publication, expired leases, retry limits,
stale tokens, scope isolation, revocation/deletion/replacement, malformed tokens,
invalid vectors, atomic staging and preservation of the previous active version.
No eval needed because this issue changes job coordination and database access,
not LLM behavior.

## Verification evidence — 2026-12-02

Verified against a fresh loopback-only `pgvector/pgvector:0.8.7-pg17-bookworm`
container, using generated private credentials and disposable per-test databases.
Migrations ran as the actual non-superuser `hr_migrator`; runtime tests used all
four actual role logins. No `.env` file or real HR data was read.

| Check | Result |
| --- | --- |
| Unit tests: `uv run --locked --no-sync pytest -q tests/unit` | 334 passed |
| Integration: `uv run --locked --no-sync pytest -q -m integration` | 158 passed, 378 deselected |
| Full regression: `uv run --locked --no-sync pytest -q` | 536 passed |
| `git diff --check` | Passed |

Final runs had zero failures and zero skipped tests, including `/health`,
connector and authorization regressions. Existing upstream LangSmith deprecation
warnings remain (17 warnings). No linter/type checker is configured; none was
added. No dependencies changed. The disposable container and generated test
credentials were removed after verification; the owner's database was untouched.
