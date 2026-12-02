# Database authorization (DEV-82)

This is the database authorization foundation described in `plan.md`. It does
not implement OIDC, uploads, job claiming, publication, or a reporting catalog.
Those use cases must add narrowly granted atomic operations in their own slices.
No dependencies or runtime Python interfaces changed.

## Provisioning order

Use a dedicated application database on PostgreSQL 17 with pgvector. Cluster
roles have fixed names; use a separate PostgreSQL cluster for an independent
installation that needs different identities. Never run test provisioning on a
shared or production server.

1. As DBA, install pgvector in `public`, then run the two files below while
   connected to the intended application database. Supply standard PostgreSQL
   connection settings privately through process configuration, a protected
   password file or your secret manager. Never paste passwords into commands.
   `--single-transaction` makes each provisioning file atomic.

   ```bash
   psql --no-psqlrc --set ON_ERROR_STOP=1 --single-transaction --file docker/postgres/provision-roles.sql
   psql --no-psqlrc --set ON_ERROR_STOP=1 --single-transaction --file docker/postgres/provision-database.sql
   ```

2. Configure separate authentication for `hr_migrator`, `hr_app`, `hr_ingest`,
   `hr_retrieval` and `hr_reporting`. Newly created roles have no password; they
   cannot use password authentication until configured. Use your secret manager
   or interactive psql `\password role_name`, not a SQL file containing a password.
   Restrict server authentication/network access and require certificate-verified
   TLS in production. Provisioning rejects privileged or member roles, and rejects
   runtime ownership in the connected database; it does not silently repurpose
   existing privileged identities. Re-running it preserves passwords.

3. Supply `MIGRATION_DATABASE_URL` for **hr_migrator**, then run:

   ```bash
   uv run --locked python -m hr_intelligence_platform.backend.adapters.migrations
   ```

   On a fresh installation this login owns the schemas, ledger, tables, policies
   and functions. It has database CREATE but no superuser, CREATEROLE, CREATEDB or
   RLS bypass. Forced RLS also applies to the owner. If revision 0001 was deployed
   by a different identity, the DBA must review and transfer only the relevant
   object ownership to the deployment identity before upgrading. Do not use
   blanket `REASSIGN OWNED` on a shared database or disable RLS for an upgrade.

4. Set each runtime DSN to its matching login. Never share the migration DSN with
   the API, worker, agent tools or UI. Start processes only after provisioning
   and both migrations succeed.

The database provisioning file revokes PUBLIC database access and temporary-table
creation, grants CONNECT to the five logins, and grants database CREATE only to
the migration identity. It removes runtime/public creation in `public`. Review
existing explicit grants to unrelated operator roles separately; the script
does not revoke legitimate DBA access.

## Permissions and policy behavior

| Login / DSN | Current permissions |
| --- | --- |
| `hr_app` / `APP_DATABASE_URL` | Read authorized live document metadata, version metadata without PDF bytes, job status and referenced profiles; append scoped audit events. |
| `hr_ingest` / `INGEST_DATABASE_URL` | Claim jobs through the restricted routine; read only the current lease’s live document, source PDF, profile, job and staged chunks/cache with a current **write** ACL; append scoped audit events. |
| `hr_retrieval` / `RETRIEVAL_DATABASE_URL` | Read authorized live documents, active-version chunks, their cache entries and profiles; append scoped audit events. No PDF bytes. |
| `hr_reporting` / `REPORTING_DATABASE_URL` | Scoped audit INSERT and SELECT on the two DEV-95 approved aggregate views. No document data or reporting source-table access. |
| `hr_migrator` / `MIGRATION_DATABASE_URL` | Deployment DDL and object ownership; never a runtime identity. |

All eight original tenant tables retain enabled and forced RLS. Missing, empty
or malformed tenant/principal settings deny data access. The connector binds
verified UUIDs with parameterized, transaction-local settings. Scope clears after
commit and rollback, including pooled connection reuse. These settings are a
trusted-service boundary: database credentials allow SQL, so a compromised
service could choose other scope values. OIDC validation and restricting raw SQL
to trusted application code remain required before exposing data endpoints.

Only unrevoked principal ACLs are supported now. A write ACL also permits reading;
a read ACL does not permit ingestion source access. Group entries never authorize
access until verified group membership is implemented. Deleted documents are
invisible, and retrieval chunks must match the document's active version. Cache
visibility follows authorized chunks, so a shared tenant profile alone cannot
expose another document's embedding. Revocation is checked for each statement
under the connector's default READ COMMITTED isolation.

ACL lookup is deliberately one-way: ACL self-read → document → version/chunk →
cache/profile. The authorization lookup helpers remain SECURITY INVOKER and gain
no owner privileges. Revision 0005 adds narrowly granted document operation
routines with scoped owner policies under forced RLS; see
[PDF upload operations](document-uploads.md). Helpers use qualified names and a fixed search path;
PUBLIC cannot execute them. Future deployment-created functions and tables
remain private by default.

Direct writes to documents, ACLs, versions, jobs, chunks and embeddings remain
denied. Upload/ACL bootstrap and soft deletion now use the reviewed transactional
operations in revision 0005. Revision 0006 adds fenced worker writes, claim/reclaim and publication through
restricted routines; see [job leasing and recovery](job-leasing.md).
This prevents self-granting access, fabricating a lease or activating staged data.
Audit records can only be appended within the current tenant and pseudonymous
principal; runtime logins cannot read, update, delete or truncate the ledger.
Read-only retrieval/reporting transactions cannot append audit events: the future
application audit writer must use a separate authorized write transaction.

## Reporting view boundary

Revision 0009 adds the [DEV-95 catalog and reporting views](reporting-metrics.md).
Grant SELECT only on each reviewed aggregate view; never grant blanket access to future relations. Use a
non-bypass deployment owner, forced tenant/principal RLS on underlying sources
and `security_barrier=true` on owner-executed views. The source policy must apply
to the view owner and use the caller's trusted transaction scope. Without an
allow policy forced RLS intentionally denies even the owner. Review aggregate
semantics, metric permissions and minimum group sizes when adding the catalog.

The live tests create a synthetic source and approved/unapproved views as the
actual migration login. They prove the reporting login sees only its scoped
aggregate, cannot select the source, and cannot read an unapproved view. This is
boundary coverage, not approval of real HR metrics.

## Verification

Use an isolated administrative test server with generated test credentials.
Supply these privately, without loading `.env` into test output:

- `HR_RUN_MIGRATION_TESTS=1`, `MIGRATION_TEST_DATABASE_URL`: test administrator.
- `MIGRATION_ROLE_TEST_DATABASE_URL`: actual `hr_migrator` login on that server.
- Four runtime DSNs above: actual matching `hr_*` logins on that server.
- `HR_RUN_DB_TESTS=1`: enables existing connector integration checks too.

The shared fixture creates/drops randomly named `hr_test_*` databases. It runs
role provisioning, grants test-database access and installs pgvector. Roles are
cluster-scoped and are not dropped by individual tests. Dispose of the isolated
test server after verification. Use DBA provisioning to set generated role
credentials before running the actual-login checks.

```bash
uv run --locked pytest -q tests/unit
uv run --locked pytest -q -m integration
uv run --locked pytest -q
```

Tests cover allowed/denied access, another tenant, another principal, malformed
scope, revoked/deleted documents, inactive retrieval, cache isolation, original
PDF restrictions, scoped append-only audit, pool reuse/rollback, object ownership,
privilege escalation and future-object defaults. They test actual logins, not
just an administrator switching roles. OIDC expiry belongs to API authentication;
this migration never accepts or validates access tokens.

No eval needed because DEV-82 changes database permissions and row policies,
not LLM behavior. Production rollout and backup restoration remain operator work.

## Verification evidence — 2026-12-01

Verified with the locked Python 3.15 environment against a fresh, loopback-only
`pgvector/pgvector:0.8.7-pg17-bookworm` container. Tests installed both migrations
under the actual non-superuser `hr_migrator` login, then exercised all four actual
runtime logins. Credentials were generated for this disposable server, and no
`.env` or real HR data was read. A fixture failure initially displayed a generated
test DSN; fixture diagnostics now mask DSNs, that container was destroyed, and
verification continued with new credentials on a replacement container.

| Check | Result |
| --- | --- |
| `uv run --locked --no-sync pytest -q tests/unit` | 139 passed |
| `uv run --locked --no-sync pytest -q -m integration` | 76 passed, 183 deselected |
| `uv run --locked --no-sync pytest -q` | 259 passed |
| `git diff --check` | Passed |

Final runs had zero failures and zero skips, including `/health` and connector
regression coverage. The 76 integration cases include 49 DEV-82 authorization
checks. Existing upstream LangSmith deprecation warnings remain. No linter/type
checker is configured, and none was added. No dependencies changed. The isolated
test container was removed; the owner's existing database was not modified.
