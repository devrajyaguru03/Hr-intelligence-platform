# Database pool lifecycles (DEV-84)

A pool reuses a bounded set of connections. API and worker composition roots own
those connections; domain and application services receive capability interfaces,
never construct pools, and never receive connection credentials.

## Which process opens which pool

| Process mode | Required settings | Maximum connections per process |
| --- | --- | --- |
| API liveness only (`create_app()`, no OIDC) | None | 0 |
| API with OIDC identity | `APP_DATABASE_URL` | 4 |
| API with injected business adapter factory | `APP_DATABASE_URL`, `RETRIEVAL_DATABASE_URL`, `REPORTING_DATABASE_URL` | 12 |
| Worker (`worker_resources(factory)`) | `INGEST_DATABASE_URL` | 4 |

Identity reuses the API application pool when business adapters are configured.
The existing default entry point still exposes `/health`; supplying database
configuration alone does not enable future document/question routes or a worker
polling loop. Those ship with their vertical slices.

Each pool opens during startup with `open(wait=True, timeout=5)`. A missing or
unsafe required role configuration stops startup. Pools already opened close
if a later pool, model setup, or adapter factory fails. Normal shutdown and
worker workflow exceptions also close resources. API dependency state is removed
on shutdown. Database startup errors expose only a role setting name, not a DSN.

API resource setup and cleanup run through FastAPI's thread-pool context manager,
so synchronous network work cannot block the asynchronous event loop. Existing
authentication dependencies are synchronous FastAPI dependencies and use its
bounded AnyIO worker pool (40 concurrent worker threads by default). Keep future
synchronous database handlers as `def` handlers, or explicitly offload them; never
call these adapters directly from `async def` handlers. Shutdown has a separate
exit limiter so it can release resources even when request threads are occupied.
The worker resource context is synchronous; its caller owns worker concurrency.

## Transport and limits

Use each component's distinct, non-owner runtime login. Keep deployment and
administrative credentials separate. Supply DSNs privately through deployment
secrets; do not paste them into commands, logs, issues, or documentation.

Every role validates transport before pool creation. Remote connections must
explicitly specify `sslmode=verify-full` with the trusted CA and matching database
hostname. All pools force `gssencmode=disable` so GSS encryption cannot take
precedence over certificate-verified TLS. Explicit conflicting GSS settings on
remote DSNs are rejected. Configure certificates using deployment secrets.

Only explicit `localhost`, `127.0.0.1`, or `::1` hosts qualify for local development
without TLS verification. Remote address overrides, multi-host strings, omitted
hosts and service files do not qualify for this exception. Production databases
must use a remote hostname and verified TLS; the local exception is only for
trusted local development. Do not use a loopback proxy to bypass production TLS.

Pools start with one connection and allow at most four by default. The connector
accepts a validated integer override from 1 through 100 for controlled deployments
and tests. Pool acquisition, connection establishment and pool startup have
five-second timeouts. Each pool allows at most its connection limit in queued
waiters; further acquisitions fail promptly. Transactions have a five-second SQL
statement timeout; retrieval/reporting transactions are read-only.

## Connection budgeting

Compute a budget per database server:

`API replicas × API processes × sum(API role pool limits)`

`+ worker replicas × worker processes × ingestion pool limit`

`+ migration, operator, monitoring and recovery headroom`

For example, two API replicas with one process and three four-connection pools
use at most 24 connections. Two single-process workers add 8. Reserve additional
capacity before comparing the total with PostgreSQL's `max_connections`; never
allocate its entire capacity to runtime pools. Pools belong to a process and
must open after process creation, never before a fork.

## Transaction identity and verification

`PostgresConnector.transaction()` accepts tenant and principal UUIDs from verified
scope and binds them with parameterized, transaction-local SQL. Both settings
expire on commit or rollback. Never bind request-body identity or set persistent
session identity. Authorization still depends on forced RLS and the object's
current ACL; pool cleanup does not replace those checks.

Run offline checks with `uv run pytest -q -m 'not integration'`.
Run database checks only against an approved isolated PostgreSQL 17 + pgvector
server. See [database-authorization.md](database-authorization.md) for the private
test settings. Enable `HR_RUN_DB_TESTS=1` and `HR_RUN_MIGRATION_TESTS=1`, then run
`uv run pytest -q`. Integration fixtures create and remove random databases.

DEV-84 coverage alternates synthetic tenants/principals on the same physical
connection under each actual runtime login. After commit, application exception,
and SQL exception, both settings are empty and unscoped data reads return no
rows. Existing tests also prove denied access, cross-tenant isolation, immediate
revocation and read-only reader transactions. No eval needed because database
resource composition does not change LLM behavior.

## Verification evidence — 2026-12-02

Verified in the locked Python 3.15 environment against a fresh, loopback-only
`pgvector/pgvector:0.8.7-pg17-bookworm` container. Test credentials were generated
in memory and supplied through subprocess environments. No `.env` or real HR data
was read. The disposable container was removed after the run.

| Check | Result |
| --- | --- |
| `uv run --locked --no-sync pytest -q -m 'not integration'` | 308 passed, 100 integration cases excluded in the final suite |
| `.venv/bin/python -m pytest -q tests/unit` | 264 passed |
| `.venv/bin/python -m pytest -q -m integration` | 100 passed, 308 deselected |
| `.venv/bin/python -m pytest -q` | 408 passed |

All executed checks had zero failures and zero skips. The offline run preceded
the 12 new integration cases, so its reported deselection count was 88. Existing
LangSmith deprecation warnings remain. The full suite includes `/health`, model
composition, authentication, denied/revoked access and connector regressions.

Transport follows PostgreSQL's documented `verify-full` and GSS precedence rules:
[PostgreSQL connection settings](https://www.postgresql.org/docs/17/libpq-connect.html).
Synchronous offloading follows [AnyIO worker thread guidance](https://anyio.readthedocs.io/en/stable/threads.html).
