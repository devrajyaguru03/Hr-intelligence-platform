# OIDC identity and trusted scope (DEV-83)

Employee ID and password sign-in is available with `HR_AUTH_MODE=employee`. See
[employee login setup](employee-login.md); OIDC remains the default mode.

The DEV-102 [Streamlit login service](streamlit.md) performs browser sign-in and
keeps access tokens server-side. API token verification and fresh membership
checks described below remain authoritative.

The API verifies an OIDC provider's signed JWT access token, then resolves current
membership from PostgreSQL. A token proves identity; it never grants tenant scope
or capabilities by itself. The existing `/health` endpoint remains public.

## Configure the provider

Set these deployment-controlled, nonsecret settings before starting the API:

| Setting | Meaning |
| --- | --- |
| `HR_OIDC_ISSUER` | Exact HTTPS issuer, including any trailing slash. |
| `HR_OIDC_AUDIENCE` | Dedicated API access-token audience; never a browser client/ID-token audience. |
| `HR_OIDC_JWKS_URL` | Exact HTTPS public signing-key endpoint approved for that provider. |

Set all three together. Partial or unsafe configuration stops startup. If none
are configured, liveness still works and protected dependencies return 503.
The provider must issue RS256 tokens with integer `iat`/`exp`, a nonempty `sub`,
the exact issuer, and the exact single API audience. `nbf`, when present, is also
validated. Configure the identity provider to distinguish API access tokens from
ID tokens using this dedicated audience. Signing keys must be public RSA keys of
2048–4096 bits. No additional package or dependency was added for this feature.

The JWKS client verifies TLS certificates, disables environment proxy inheritance,
rejects redirects, and only contacts the configured URL. Token-provided key URLs
and embedded keys are rejected. Deployment operators must restrict network egress
to the approved provider. Endpoints must use HTTPS on port 443 without embedded
credentials or fragments. Provider responses are bounded to 64 KiB and 32 keys.
Network operations have five-second timeouts and a checked five-second download
budget; one blocked read can extend the download budget by its read timeout.
Waiting for the shared refresh lock is bounded to five seconds too.

## Provision and revoke membership

Apply the migrations using the existing deployment workflow in
[migrations.md](migrations.md). Revision `0003_identity.sql` adds
`app.identity_memberships` and `app.authentication_events`; earlier migrations
are unchanged. Configure `APP_DATABASE_URL` using the existing least-privilege
`hr_app` login. Startup rejects remote identity database connections without
`sslmode=verify-full`, as
described in [database-authorization.md](database-authorization.md).

A trusted DBA provisions each `(issuer, subject)` binding with a tenant UUID,
pseudonymous principal UUID, and an explicit subset of:

- `documents:read`
- `documents:write`
- `reports:read`

Capabilities are independent: granting write does not implicitly grant an API
read capability. Do not derive membership from email domains, request bodies,
headers, model arguments, or token tenant/role claims. The pilot deliberately
allows one tenant binding per issuer/subject. Supporting multiple selectable
memberships needs a separately reviewed selection contract; there is no fallback
that silently chooses among tenants.

Only a trusted administrative database connection can provision membership or
set `revoked_at`. Runtime roles cannot insert, update, delete, or truncate these
bindings. Forced row-level security lets `hr_app` read only the issuer/subject
bound by the verified-identity adapter. Other runtime roles cannot read the table.
Every request looks up membership again: revocation or changed capabilities take
effect on the next request, including requests using an otherwise valid token.
Document access still needs the document ACL check on every read; membership is
not a replacement for document authorization.

## Use the dependencies

API handlers use `Depends(request_scope)` to obtain an immutable `TrustedScope`,
or `Depends(require_capability("documents:read", object_access=True))` for a
capability check. The object flag returns the same generic 404 used for missing,
revoked, and inaccessible objects. The concrete document/report adapter must still
perform its per-object authorization check. No document/question route is shipped
by this issue; those vertical slices must attach these dependencies when added.

The composition root in `backend/main.py` owns and closes the HTTP client and
application pool. It reuses the application pool when business dependencies are
configured. Business-layer authentication depends on small protocols and does
not import HTTP, database, or agent libraries.

Clients send exactly one `Authorization: Bearer <access token>` header. Missing,
malformed, expired, or invalid tokens receive 401 and `WWW-Authenticate: Bearer`.
Valid identities without active membership or a required general capability get
403. Provider/database/audit failures get 503. Errors contain only a generic
message and a server-generated correlation UUID, also returned in
`X-Correlation-ID`. A client-supplied correlation header cannot overwrite it.

## Token renewal and signing-key rotation

The identity provider/client owns sign-in and token renewal. The API stores no
refresh token and performs no refresh-token exchange. Renewed access tokens go
through the same verification and fresh membership lookup as initial tokens.

Public keys are cached for five minutes. An unknown key ID can trigger a refresh,
with a global 30-second refresh cooldown to bound attacker-triggered traffic.
An unknown key seen during that cooldown returns 401; retry after the cooldown.
Publish overlapping old/new keys before issuing tokens with the new key. A key
removed by the provider is rejected after the next successful refresh, or within
five minutes when no refresh is triggered. Membership revocation remains checked
every request regardless of this signing-key cache.

Expired caches are never used after a provider outage. Known unexpired keys can
still verify tokens during that interval. Provider failures and cooldown after a
failed expired-cache refresh return 503; malformed tokens and unknown IDs do not
expose key contents or provider errors.

## Audit and tests

Authentication/authorization decisions append only allowlisted metadata to
`app.authentication_events`. Unverified sign-ins have no tenant or actor; verified
subjects are represented by a SHA-256 digest of the issuer/subject pair, not the
subject itself. This is a pseudonym, not a guarantee of anonymity. Scoped events
also record tenant/principal UUIDs. No tokens, raw subjects, questions, or document
text are persisted in these events or returned in errors. Runtime roles cannot
read/update/delete/truncate the audit ledger; a trigger also blocks mutation.
An audit write failure denies the request with 503. This durable security audit is
separate from optional telemetry, whose export must not break requests.

Run offline checks with:

```sh
uv run pytest -q -m 'not integration'
```

Database checks require an explicitly approved isolated PostgreSQL 17 + pgvector
server and the test settings described in `database-authorization.md`. Set
`HR_RUN_MIGRATION_TESTS=1` and `HR_RUN_DB_TESTS=1`, then run:

```sh
uv run pytest -q -m integration
```

Use generated test credentials and synthetic identities; never point these tests
at an application database. They create/drop their own random test databases.
Unit tests exercise signed synthetic tokens through an in-memory JWKS transport;
integration tests use the real non-owner database logins for membership, revocation,
RLS isolation, grants, and append-only audit behavior. No real provider or paid
model is contacted. No eval needed because this feature does not change LLM behavior.

HTTP regression checks reject expired, forged, wrong-audience and wrong-issuer
tokens before membership lookup, returning a generic correlated 401 and a redacted
denial audit event. A renewal/rotation sequence checks that valid renewed tokens
still observe capability removal and membership revocation, and that removed
signing keys are rejected after refresh. Database coverage also alternates verified
subjects from two tenants through a single-connection pool, checking distinct
scopes and transaction-local identity cleanup.

## Verification evidence — 2026-12-02

Verified using the locked Python 3.15 environment and a fresh, loopback-only
`pgvector/pgvector:0.8.7-pg17-bookworm` container running PostgreSQL 17.12.
Generated credentials stayed in process memory and subprocess environments;
no `.env` or real HR data was read. Tests used the actual migration and runtime
logins. The disposable container was removed after the run.

| Check | Result |
| --- | --- |
| `uv run --locked --no-sync pytest -q tests/unit` | 211 passed |
| `uv run --locked --no-sync pytest -q tests/integration/test_identity.py` | 12 passed |
| `uv run --locked --no-sync pytest -q -m integration` | 88 passed, 255 deselected |
| `uv run --locked --no-sync pytest -q` | 343 passed |

There were zero failures and zero skips. The full suite includes `/health` and
connector regression checks. Existing LangSmith deprecation warnings remain.
No eval needed because this issue does not change LLM behavior.
