# Atomic publication and retention (DEV-90)

Apply migrations 0001–0008 as the separate non-bypass `hr_migrator` deployment
identity before deploying this release. API and worker readiness require schema
revision 8. Existing migration files remain unchanged. No dependency was added.

## Publication and read visibility

The existing `app.publish_job` routine calls `app.lock_lease`, locking the job,
write ACL and document. It checks tenant, uploader, live permission, latest
requested version, deletion, lease token and expiry. Chunk count validation,
expected count, active pointer and completed job state commit together. An audit
failure rolls back the entire adapter operation. Failed and superseded jobs
leave the previous complete version active. Reads continue to use forced RLS,
checking active version and current tenant/principal ACL; revoked or deleted
content becomes invisible on the next statement, without waiting for cleanup.

DEV-90 preserves that implementation and adds concurrent deletion/replacement
regressions. No API contract changes are needed.

## Retention policy

Cleanup is a separate operator command and is disabled unless the operator
explicitly supplies `HR_RETENTION_DAYS` (integer 1–36,500). There is no implicit
retention lifetime. `HR_RETENTION_BATCH_SIZE` optionally sets 1–100 candidates
per category per invocation, default 25. Example operator policy:

```sh
HR_RETENTION_DAYS=30 HR_RETENTION_BATCH_SIZE=25 \
  uv run --locked python -m hr_intelligence_platform.backend.retention_worker
```

The example's 30 days is illustrative; the data owner must choose the deployed
policy. Supply `INGEST_DATABASE_URL` through the deployment secret manager, never
in a command or repository file. The command opens only the ingestion pool,
checks readiness, runs one transaction, and prints committed version/embedding
counts. It needs no tokenizer, model configuration or paid model call. Schedule
repeated invocations with an operator-managed scheduler and avoid tight polling.
Scheduling deployment itself is outside DEV-90.

Eligibility is calculated using database time at statement start:

- A live document's version is eligible only after it is neither active nor
  latest requested, and its `retired_at` age reaches the retention lifetime.
  A pointer-update trigger records that retirement time under the document lock.
  Migration 0008 gives already-obsolete versions a full lifetime from deployment.
- A deleted document's versions become eligible when `deleted_at` reaches the
  lifetime. Deletion invalidates worker authorization immediately; an old lease
  cannot reactivate it. Cleanup clears expired deleted pointers and removes
  associated chunks, jobs and version rows, including the stored PDF bytes.
- A failed latest-requested version stays protected until another version is
  requested or the document is deleted. The previous active version also stays
  protected even when a replacement fails.
- An embedding is eligible only when its creation age reaches the lifetime and
  **no chunk in any document references it**. Young orphan entries wait for a
  later pass. Shared and revoked-document references still protect entries.

The batch bounds version candidates and embedding candidates independently.
Each version's dependent chunks and single job are removed together. A zero
result may mean locks were skipped, data is protected, or retention has not
elapsed; it does not prove that all future work is exhausted. Retry a nonzero
exit after investigating database readiness, contention or configuration. The
five-second statement timeout rolls back an oversized/contended batch; reduce
the batch size when appropriate. Batching does not guarantee that scanning a
very large database will meet that deadline; measure operational latency.

Document tombstones, ACL metadata, indexing profiles and append-only audit
history remain. Physical removal concerns application rows; PostgreSQL MVCC,
WAL and backups can retain older copies until vacuum/backup expiry. Configure
backup expiry and storage encryption with the deployment operator.

## Security and concurrency

Only the ingestion login can execute `app.purge_retained`; runtime roles receive
no new table writes. The routine is owned by non-bypass `hr_migrator`, has a fixed
`pg_catalog` search path, and runs under forced RLS with owner-only maintenance
policies. It takes no tenant, document or user identifiers from a caller and
selects eligible work itself, like the existing queue claim operation.

The maintenance marker is an internal implementation detail, **not proof of
identity**. Runtime logins cannot acquire table writes by setting it. The
definer chunk-count read now explicitly checks `document_allowed`, so a forged
marker cannot expose counts for another principal or tenant. Ingestion routines
continue to validate live leases explicitly. Transaction-local markers and
identity settings are restored after cleanup and reset on pool reuse.

Cleanup locks document rows with `SKIP LOCKED` and skips versions whose job rows
are busy, avoiding a lock-order inversion with ingestion's job-first locking.
Embedding deletion checks all references, locks candidates, and relies on the
foreign key as a final fence against concurrent references. A reference winning
that race leaves the embedding for another pass. Contention can cause a safe
ingestion retry; it cannot create a dangling chunk reference.

Each removed version or orphan embedding appends a `delete` audit event in the
same transaction. The reserved pseudonymous service actor is
`00000000-0000-0000-0000-000000000090`; it is a label, not a database login or user
credential. Events retain only identifiers, outcome and time, with no PDF text,
bytes, vectors, tokens or credentials. Audit failure rolls back deletion.

Broad runtime DELETE privileges, trusting caller-supplied tenant scope,
string-built SQL, deleting embeddings without reference checks, and logging
document text would violate AGENTS.md sections 9.1–9.3. This implementation uses
reviewed routines, bound values, current authorization and content-free audits.

## Verification

Use an approved isolated PostgreSQL 17 + pgvector instance with the actual
migration/runtime logins described in [database authorization](database-authorization.md).
Do not point integration tests at an application database. Full regression
verification also needs the existing Linux parser isolation and pinned tokenizer
from [PDF extraction](pdf-extraction.md).

```sh
uv run --locked pytest -q tests/unit
uv run --locked pytest -q -m integration
uv run --locked pytest -q
```

Focused tests are `tests/unit/test_retention.py` and
`tests/integration/test_publication_retention.py`. Existing publication, lease,
revocation, cross-tenant, health and connector regressions remain required.
No eval needed because this changes deterministic publication verification and
storage cleanup without changing prompts, models, retrieval ranking or answers.

## Verification evidence — 2026-12-02

Verification used a disposable, loopback-only PostgreSQL 17 + pgvector instance
with generated private test credentials. Migrations ran as non-bypass
`hr_migrator`; adapter and authorization tests used the actual runtime logins.
Tests used synthetic data and faked model services. No `.env` file, production
data or paid model call was used. Linux tests used the existing pinned tokenizer
and parser isolation configuration.

| Check | Result |
| --- | --- |
| Unit: `uv run --locked --no-sync pytest -q tests/unit` | 453 passed on macOS/Python 3.15 |
| Integration: final full-suite integration subset | 223 passed on Linux/Python 3.14 |
| Full regression: `uv run --locked --no-sync pytest -q` | 720 passed on Linux/Python 3.14 |
| `uv pip check` | Passed |
| `git diff --check` | Passed |

The separate integration-only run passed 222 tests before the final orphan
audit-failure regression was added; the final full run includes that additional
test and the final eligibility recheck. Final suites had zero failed or skipped
tests, including `/health`, database connectors and parser isolation. The 17
existing upstream LangSmith deprecation warnings remain. No linter or type
checker is configured; neither was added. The temporary database and generated
test credentials were removed after verification.
