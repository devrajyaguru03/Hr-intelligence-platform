# Readiness, safe errors and audit outcomes (DEV-85)

`GET /health` returns `200 {"status":"ok"}` while the API process is responding.
It does not access PostgreSQL. Use it for process liveness.

`GET /ready` returns `200 {"status":"ready"}` only when all database pools opened
for the process can execute a read-only probe, migration revision **5** is current,
and pgvector is installed in `public`. Use it before directing database-backed
traffic to the API. These endpoints expose no HR data and need no user token.

## Configuration and deployment

Provision the roles as described in [database authorization](database-authorization.md),
then apply all five migrations using the separate migration login. Revision 0004
adds `app.schema_is_current(integer)`. It is a narrowly granted `SECURITY DEFINER`
function: it reads only migration metadata using the deployment owner's permissions
and returns a boolean. All object names are qualified, its search path is fixed to
`pg_catalog`, and PUBLIC cannot execute it. Runtime logins still cannot read or
modify the private migration ledger. No existing migration was edited.

The API factory opens application, retrieval and reporting pools when application
adapters are supplied. An identity-only process opens only its application pool.
Readiness checks exactly these required pools. Running the default liveness-only
app without database adapters returns **503** from `/ready`; zero configured pools
cannot establish database readiness. `create_app(readiness=...)` permits explicit
injection of the small `ReadinessProbe` interface, including deterministic fakes.

Startup still fails fast on invalid configuration or initial pool-open failure,
and closes any pools it already opened. Readiness detects failures after startup;
it does not change that existing startup policy.

Each connection acquisition and SQL statement has a five-second timeout. Probes
run in FastAPI's worker threads, keeping synchronous database calls off the async
event loop. Checks are sequential and stop on the first failure. Allow a probe
deadline of at least 30 seconds when configuring infrastructure for three pools.
No readiness result is cached; a failed dependency is checked again next time.
Adding a required migration must also update `REQUIRED_SCHEMA_REVISION` and tests.

## Safe HTTP errors

Every HTTP response receives a new server-generated `X-Correlation-ID`. Incoming
correlation headers are ignored. Error JSON uses the same identifier:

```json
{"correlation_id":"00000000-0000-4000-8000-000000000001","message":"Provider unavailable"}
```

| Failure | HTTP status |
| --- | --- |
| Missing or invalid identity | 401 (with Bearer challenge) |
| Missing capability | 403 |
| Inaccessible object or unknown path | 404 |
| Unsupported method | 405 (with Allow header) |
| Oversized upload | 413 |
| Unsupported upload | 415 |
| Invalid request or unsupported metric | 422 |
| Unready database or unavailable provider | 503 |
| Unexpected application failure | 500 |

Public messages never contain exception details or rejected input. Unknown,
foreign-tenant and revoked objects remain indistinguishable to the caller.
Unexpected handler failures become safe 500 responses before the server can log
their private exception messages. Handlers must finish fallible operations before
starting a streaming response; errors after a stream starts cannot be rewritten.

The application logs only the fixed event name `api_request`, correlation UUID,
HTTP status and allowlisted outcome. It does not log URLs, request headers, bodies,
raw PDF bytes, tokens, personal data or exception text. Configure log formatting to
include these structured fields. This operational log is separate from the durable
security audit ledger.
Failure of this optional logging path does not break the request; mandatory
durable audit failures still fail closed.

Disable Uvicorn's independent URL access log when running the API, since arbitrary
URLs can contain private input:

```bash
uv run --locked uvicorn hr_intelligence_platform.backend.main:app --no-access-log
```

Apply the same policy to reverse proxies and other request loggers. Find a failing
request by correlation ID and status. For readiness failures, operators should
check connectivity, the configured role logins, migration deployment and extension
installation through protected administration tools; the public endpoint deliberately
does not identify the failed role or return database diagnostics.

## Durable audit contracts

Existing authentication/authorization decisions continue to use `SecurityAudit`
and the append-only `app.authentication_events` ledger. Missing/expired tokens,
revoked membership and denied capabilities keep their existing fail-closed behavior.

`AuditWriter.append(scope, event)` adds the adapter for tenant-scoped operation
outcomes in the existing `app.audit_events` ledger. `ApiDependencies.audit` is
injected with `PostgresAuditWriter` when the application factory has not supplied
its own writer. Document routes are not implemented by this issue; their future
use cases must invoke this port for access, upload, delete and denied-access events.
An audit record describes an outcome; it does not itself authorize an operation.

`AuditEvent` permits only a correlation UUID, allowlisted action/outcome, bounded
nonnegative integer latency and up to 108 evidence UUIDs. Extra fields are rejected.
Tenant and pseudonymous internal principal UUID come from a separately supplied,
verified `TrustedScope`, never a request body or model argument. The writer uses
static parameterized SQL in a separate scoped application-role transaction, so
read-only retrieval/reporting transactions do not need write privileges.

RLS rejects absent scope, mismatched tenants and forged actors. Runtime roles
cannot read, update, delete or truncate audit records. Revoked document access
does not prevent recording a denial. Database failures raise `ProviderUnavailable`
instead of silently discarding the event; future use cases must preserve this
failure contract. Atomic upload/delete auditing belongs in the same transaction
as those future mutations, rather than calling this separate-transaction writer
after a mutation has committed.

## Verification

Use the isolated test-server configuration in [database authorization](database-authorization.md).
Never point integration tests at an application database; fixtures create and drop
random disposable databases and use synthetic records only.

```bash
uv run --locked --no-sync pytest -q tests/unit
uv run --locked --no-sync pytest -q -m integration
uv run --locked --no-sync pytest -q
```

Coverage includes healthy and failed pools, stale/newer/missing schema, missing
pgvector, recovery after connection loss, safe 404/405/422/500/503 errors, generated
correlation IDs, audit input validation, append-only persistence, missing scope,
cross-tenant denial and recording outcomes after document revocation. Existing
authentication tests cover expired identities and revoked membership.

No eval needed because DEV-85 changes infrastructure, audit persistence and HTTP
error handling, not LLM behavior. No dependencies were added. No linter or type
checker is configured in the repository, and none was added.

## Verification evidence — 2026-12-02

Verified with the locked Python 3.15 environment on a fresh, loopback-only
`pgvector/pgvector:0.8.7-pg17-bookworm` Docker server. Credentials were generated
in memory for this disposable server; no `.env` or real HR data was read. Tests
applied migrations using the actual restricted `hr_migrator` login and exercised
all four runtime logins. The container and its databases were removed afterwards.

| Check | Result |
| --- | --- |
| `uv run --locked --no-sync pytest -q tests/unit` | 288 passed |
| `uv run --locked --no-sync pytest -q -m integration` | 114 passed, 332 deselected |
| `uv run --locked --no-sync pytest -q` | 446 passed |
| `git diff --check` | Passed |

There were zero failures and zero skips. The full regression suite included
`/health`, authentication, connector lifecycle, schema migrations and authorization.
The 17 existing LangSmith deprecation warnings concern `asyncio.iscoroutinefunction`.
The owner's application database was not modified. Migration 0004 and the documented
server logging configuration still need to be applied during deployment.
