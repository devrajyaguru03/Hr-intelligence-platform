# Authenticated Ask and Documents (DEV-102)

Employee ID and password sign-in is available with `HR_AUTH_MODE=employee`. See
[employee login setup](employee-login.md); OIDC remains the default mode.

The frontend calls the existing FastAPI API over HTTP. It does not open database
connections, run agents, or choose a tenant. The API verifies access tokens and
resolves current membership on every request, including every job poll and
opened citation. Read [authentication.md](authentication.md) for API identity setup.

## Sign-in architecture

The owner approved a small OIDC login service for this issue. Streamlit 1.67's
built-in login puts provider tokens in browser cookies, which conflicts with this
project's requirement to keep tokens server-side. This app therefore does not use
`st.login`, `st.user`, or Streamlit authentication secrets.

The login service uses Authlib's authorization-code flow with PKCE S256, state
and nonce checks. It verifies the ID token using the configured issuer, client
audience and signing-key endpoint. The provider must separately issue an **RS256
JWT access token for the API audience** required by the existing API. A basic
Google sign-in access token is not sufficient. Use an OIDC provider configured
for your custom API and its scopes. Do not substitute an ID token for an API token.

Both pending login state and access tokens stay in bounded server memory. Browser
cookies hold only random 256-bit handles, with HttpOnly, SameSite=Lax, and Secure
on HTTPS. Production cookies use the `__Host-` prefix to prevent another subdomain
from overwriting them; loopback HTTP uses ordinary names. Stores contain hashes
of those handles. Login attempts expire after
10 minutes; authenticated sessions expire at the earliest of ID-token expiry,
access-token expiry and one hour. There is no refresh-token storage or automatic
renewal: users sign in again after expiry. Login, access and logout decisions
append redacted events through the existing `PostgresIdentityStore`, using the
application DB login. Audit failure denies credential access. No migration or new
database grants are required. The login service owns and closes its audit pool.

Run **one login-service process and one replica** for the pilot. A restart erases
sessions and requires sign-in again. Multiple Streamlit sessions can use that
service, but do not run multiple independent broker stores behind a load balancer.

## Configuration

Supply these through process configuration or your deployment secret manager.
The application does not load `.env` or read secret files. Never paste values into
chat, logs, or source control. A missing or invalid configuration fails closed.

| Setting | Consumer and meaning |
| --- | --- |
| `HR_API_URL` | Frontend: exact API origin; HTTPS, or loopback HTTP locally. |
| `HR_LOGIN_PUBLIC_URL` | Both: exact login-service origin. |
| `HR_FRONTEND_URL` | Login service: exact Streamlit origin to return to. |
| `HR_OIDC_ISSUER` | Login service and API: approved HTTPS issuer. |
| `HR_LOGIN_AUTHORIZE_URL` | Login service: exact approved HTTPS authorization endpoint. |
| `HR_LOGIN_TOKEN_URL` | Login service: exact approved HTTPS token endpoint. |
| `HR_OIDC_JWKS_URL` | Login service and API: exact approved HTTPS signing-key endpoint. |
| `HR_LOGIN_CLIENT_ID` | Login service: confidential OIDC client ID. |
| `HR_LOGIN_CLIENT_SECRET` | Login service only: provider client credential. |
| `HR_LOGIN_SERVICE_SECRET` | Both: a separate random ASCII secret of 32–128 characters, without whitespace. Protects server-to-server credential lookup/revocation. |
| `HR_LOGIN_SCOPE` | Login service: space-separated provider scopes, including `openid` and the custom API scope if required. Defaults to `openid`. |
| `HR_LOGIN_AUDIENCE` | Login service: optional provider authorization-request audience parameter. Configure the provider to match `HR_OIDC_AUDIENCE` on the API. |
| `APP_DATABASE_URL` | Login service: existing least-privilege application login for append-only security audit. Remote connections require `sslmode=verify-full`. |

The login service and frontend must share the same hostname and URL scheme,
so the browser sends its opaque cookie to the Streamlit connection. For local
development use `http://localhost:8501` for Streamlit and
`http://localhost:8502` for login. Register
`http://localhost:8502/callback` as the exact OIDC redirect URI. Do not mix
`localhost` with `127.0.0.1` for these two services.

Production uses authenticated HTTPS ingress on the same hostname. Route
`/login` and `/callback` to the login service and Streamlit's remaining paths to
Streamlit. Route `/internal/session` and `/internal/logout` only for the trusted
frontend server, retaining service-secret authentication. Provider URLs and API
origins come from deployment configuration; no user or model can choose them.
Keep provider egress restricted to the exact configured endpoints. Certificate
verification stays enabled and redirects/proxy-environment inheritance are disabled.

Use the reverse proxy to enforce HTTPS, HSTS, request/header limits and ingress
rate limits. Do not log cookies, authorization headers, callback query strings,
request/response bodies, or WebSocket payloads. Disable access logs on this service
as shown below: authorization codes appear in callback URLs. Raw Authlib debug
logging and FastAPI telemetry are disabled in the broker. Streamlit usage telemetry
is disabled in the run command.

## Run

Install the locked dependencies, then start the existing API and ingestion worker
using their existing runbooks. Start these two additional processes with the
configuration above privately available to each process:

```sh
uv sync --locked --dev
uv run uvicorn hr_intelligence_platform.frontend.auth_server:create_login_app --factory --host 127.0.0.1 --port 8502 --workers 1 --no-access-log
uv run streamlit run src/hr_intelligence_platform/frontend/streamlit_app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true --client.showErrorDetails none --browser.gatherUsageStats false
```

Streamlit and Authlib are new direct dependencies, pinned to 1.67.0 and 1.9.11.
Authlib uses HTTPX2, already present in the project lockfile; it is now also an
explicit pinned dependency so the broker handles its transport errors correctly.
The typed company API client continues to use HTTPX 0.29.0.

## Use

1. Open Streamlit and select **Sign in**. Complete company-provider sign-in.
2. **Ask:** enter a question and optionally select document, SQL, both or automatic
   sources. Submit once. The page distinguishes complete, partial, clarification
   and insufficient-evidence results. Document evidence shows page/version/chunk;
   reports show metric, filters, period, units, exact results and observation time.
3. Open a cited page to recheck access. A revoked/unavailable citation removes the
   retained answer and shows a generic error instead of displaying an old page.
4. **Documents:** choose a PDF up to 10 MiB and submit. An existing document UUID
   optionally creates a revision. The client uses a fixed filename and checks size
   and signature; the API and isolated worker remain the authoritative validators.
5. The submitted job/version/document IDs survive ordinary Streamlit reruns.
   Processing status polls with 1, 2, 4, 8, 16, then 30-second intervals. Transient
   polling errors retain the job for retry; complete/failed/superseded jobs stop
   polling. Page coverage and terminal failure reasons are explicit.
6. Sign out to revoke broker credentials and clear local answers, job IDs and
   widgets. Expiry or authentication denial clears local company results and asks
   for sign-in again. No company results use a shared Streamlit cache.

Forms submit only on an explicit button click. Successful uploads are remembered
by content hash and revision ID in the private session (up to 32 entries). POSTs
are never automatically retried. If a connection fails after the server accepted
an upload, its outcome is uncertain; a deliberate retry uses the API's existing
document/version deduplication rules. A new page session or service restart does
not recover the prior session's jobs automatically.

## Verification

For connected screen/API/worker/database coverage and the deployed two-tenant
acceptance checklist, see [complete user journey verification](user-journeys.md)
(DEV-103). Terminal upload failures include a specific next step and job reference;
partial answers explain which evidence remains and how to retry or request support.

```sh
uv run pytest -q tests/unit/test_frontend_client.py tests/unit/test_frontend_session.py tests/unit/test_frontend_auth.py tests/unit/test_frontend_views.py
uv run pytest -q tests/contract/test_frontend_api.py
```

After approval and provision of an isolated PostgreSQL test server, use the
configuration in [database-authorization.md](database-authorization.md):

```sh
uv run pytest -q tests/integration/test_frontend_auth_database.py
uv run pytest -q
```

Provider-wire tests use real Authlib and synthetic RSA-signed responses over an
in-memory transport. Screen tests use Streamlit AppTest. Database tests exercise
the actual non-owner audit login and cleanup. No real provider, HR content or paid
model is contacted. No eval needed because DEV-102 changes presentation and HTTP
interaction, not prompts, agents, retrieval, routing or answer generation.

Live company-provider sign-in still requires the identity administrator's actual
public endpoints, client registration and privately provisioned secrets. Verify
that deployment configuration before granting production access.

## Verification evidence — 2026-12-03

The final Linux/Python 3.14 regression run passed **1,387 tests, zero failures and
zero skips**, using the locked dependencies and a fresh PostgreSQL 17/pgvector
container. This includes the frontend screens, real Authlib protocol checks,
actual-role broker auditing, `/health`, connector regressions and all 20 Linux
parser/ingestion cases. The macOS/Python 3.15 runs also passed; their 20
platform-specific skips were covered by the final Linux run. Existing upstream
LangSmith/DeepEval deprecation warnings remain.

Unit checks, API contracts and database integration checks ran separately before
the final full regression. `uv pip check`, the offline lockfile consistency check
and `git diff --check` passed. No linter/type checker is configured, and none was
added. The test database used generated credentials and synthetic data and was
removed afterwards. The Linux test image contains dependency manifests only;
repository sources were mounted read-only without `.env` or `.git`.

No real-provider sign-in or paid LLM evaluation was run. Provider wiring is a
deployment prerequisite, separate from the passing synthetic protocol coverage.
