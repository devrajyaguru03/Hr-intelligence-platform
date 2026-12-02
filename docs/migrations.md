# PostgreSQL migrations (DEV-81)

Run migrations once per deployment, before starting compatible API/worker code.
Run from the repository root; deploy the `migrations/` directory with the code.
The Python wheel alone does not include these deployment artifacts.

## Prerequisites and execution

Use PostgreSQL 17 with pgvector installed in `public` by the database administrator.
Compose already installs that extension for fresh volumes. Use a separate
deployment identity with database CREATE and schema ownership privileges, not
any of the four runtime identities. The runner never creates runtime logins or
reads `.env` files. Supply `MIGRATION_DATABASE_URL` through the process secret
environment; never paste its value into commands, logs or source files.
Remote connections require `sslmode=verify-full` and the correct CA configuration.
The CLI permits local development connections on loopback without TLS.

```bash
uv run --locked python -m hr_intelligence_platform.backend.adapters.migrations
```

The runner loads contiguous `0001_description.sql` files, takes a
transaction-scoped advisory deployment lock, validates the exact applied
revision/name/SHA-256 prefix, then executes pending SQL and records it in
`migration_control.schema_revisions`. A repeated run applies zero revisions.
Concurrent runners wait for the lock (up to 10 seconds). Each SQL statement has
a 60-second timeout and connection setup has a five-second timeout. A failed
batch rolls back all changes made by that invocation, including ledger entries.
Existing successful deployments remain intact. Context managers release the
lock and connection on success or failure.

Use a dedicated, idle autocommit connection when calling `apply_migrations`
directly. Its caller owns connection cleanup and transport configuration; the
public deployment CLI enforces transport checks. Do not use application pools.

## Schema and security boundaries

The initial migration creates document metadata, principal/group ACL entries,
immutable PDF versions, ingestion job records, immutable indexing profiles,
tenant-scoped embedding cache, page-local chunks and append-only audit records.
Revision 0009 adds administrator-curated reporting sources and restricted aggregate
views. See [reporting definitions and security](reporting-metrics.md) before
loading facts or using the reporting login. The original migration itself does
not define HR reporting semantics.

All dependent keys include tenant scope. Version pointers also include document
scope. Content/profile uniqueness deduplicates uploads per document. Cache keys
include tenant, normalized text hash and profile; the caller computes normalized
text hashes. Vectors must match their profile dimension, and chunks must reference
the same profile as both their version and embedding. The generic vector column
allows parallel immutable profiles; a later measured ANN index must target one
profile/dimension. No model selection is hard-coded in this migration.

PDF bytes are bounded at 10 MiB, start with `%PDF-`, and must match their SHA-256.
These database checks supplement future streamed upload validation and worker
parsing; a signature alone does not prove a PDF is safe or structurally valid.
Extraction coverage stores page numbers separately from total pages. Jobs store
lease fields, attempts and allowlisted terminal reasons; claiming, renewal,
fencing and atomic publication are later application operations.

Revision 0001 enables and forces row-level security with no allow policies.
Revision 0002 adds scoped-login grants and document policies; follow the
[DEV-82 provisioning runbook](database-authorization.md) before applying it.
Do not disable RLS to make application reads work.
Audit rows have no free-form text payload; actors are pseudonymous UUID references.
Statement triggers reject audit UPDATE, DELETE and TRUNCATE, even for empty tables.
Version source fields and indexing profiles reject rewriting. Default public
function execution is revoked. An administrator who can disable triggers or
change ownership remains a trusted operator; external tamper-evident audit
storage and retention controls are separate operational work.

## Change and recovery procedure

Add the next numbered SQL file; never edit, remove or rename an applied file.
Migration files are trusted reviewed deployment code, not input from an API,
model, tenant or uploaded file. They must not contain COMMIT, ROLLBACK, explicit
transaction control, nontransactional DDL or secrets. The runner owns the batch
transaction. Use schema-qualified identifiers and bind application data values.

On failure the CLI emits a generic message without SQL, DSNs or raw database
errors. Review repository revisions and server health through protected operator
tools. Correct an unapplied migration and retry. If history differs, restore the
original applied files; do not delete ledger rows or change stored checksums.
Use a new additive migration for a deployed schema correction. Back up before
production deployment and rehearse restoration separately; no destructive down
migration is provided.

## Verification

```bash
uv run --locked pytest -q tests/unit/test_migration_runner.py
uv run --locked pytest -q -m 'not integration'
```

Live migration tests require explicit approval for database use. Set
`HR_RUN_MIGRATION_TESTS=1` and supply `MIGRATION_TEST_DATABASE_URL` privately,
pointing to an **isolated administrative test server**, then run:

```bash
uv run --locked pytest -q tests/integration/test_migrations.py
```

The test administrator needs CREATEDB, CREATEROLE and permission to provision
pgvector and seed synthetic rows while bypassing RLS. This authority exists only
for test setup/constraint verification. Tests create randomly named `hr_test_*`
databases and provision the fixed runtime roles on the isolated server. Original
constraint checks also create restricted NOLOGIN roles and exercise them via
`SET LOCAL ROLE`, and remove their own objects. Never point this setting at a
shared or production server. Application/runtime identities must never have
these administrative privileges. Without the explicit flag tests skip; skips
are not completion evidence.

Coverage includes fresh/repeated/concurrent installs, lock waiting, checksum
drift, failed deployment rollback, cross-tenant foreign keys, duplicates, vector
dimensions/profile alignment, unsafe source metadata and append-only audit
protection. Provisional RLS denies missing, wrong, malicious and revoked scope
even after accidental table grants. These checks do not establish final ACL
semantics on their own: [DEV-82 actual-login checks](database-authorization.md)
cover the final grants and row policies separately. OIDC expiry belongs to the
identity milestone.

No eval needed because DEV-81 changes database structure and deployment behavior,
not prompts, routing, retrieval algorithms or answer generation.

## Verification evidence — 2026-12-01

Verified on Python 3.15 using the existing locked environment and a fresh
`pgvector/pgvector:0.8.7-pg17-bookworm` container bound to loopback. Generated
test credentials stayed in the test process environment; no `.env` was read.
The container and its disposable databases were removed after verification.

| Check | Result |
| --- | --- |
| `uv pip check` | 122 installed packages compatible |
| `uv run --locked --no-sync pytest -q tests/unit` | 138 passed |
| `uv run --locked --no-sync pytest -q -m 'not integration'` | 182 passed, 27 deselected |
| `uv run --locked --no-sync pytest -q -m integration` | 27 passed, 182 deselected |
| `uv run --locked --no-sync pytest -q` | 209 passed |

There were zero failed or skipped tests. Integration coverage included all four
actual restricted connector logins; the full suite included `/health`. Existing
upstream LangSmith deprecation warnings remain. No linter or type checker is
configured in this repository, and no dependencies were added. These results
verify the isolated test deployment; migrations were not applied to the owner's
existing application database.
