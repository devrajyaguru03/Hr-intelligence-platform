# Employee ID and password sign-in

Set `HR_AUTH_MODE=employee` on the API and login service to use local employee
accounts. OIDC remains available with `HR_AUTH_MODE=oidc` (the default). Unknown
modes fail startup. Employee mode does not require any OIDC settings.

## Local setup

Apply the new additive migration first, using your deployment login privately
configured as `MIGRATION_DATABASE_URL`. No existing migration is rewritten.

```sh
uv sync --locked --dev
uv run --env-file .env python -m hr_intelligence_platform.backend.adapters.migrations
```

Set these nonsecret values in your private process configuration:

```dotenv
HR_AUTH_MODE=employee
HR_API_URL=http://localhost:8000
HR_LOGIN_PUBLIC_URL=http://localhost:8502
HR_FRONTEND_URL=http://localhost:8501
```

Keep `APP_DATABASE_URL` configured with the existing restricted application login.
Both Streamlit and the login service need the same private
`HR_LOGIN_SERVICE_SECRET` (32–128 ASCII characters with no whitespace). Generate
one with `openssl rand -hex 32` and save it privately, never in source control.
Keep database and model configuration for enabled business features as described
in their existing runbooks. Authentication alone does not enable question models,
seed reports, or grant access to documents.

Start each process in its own terminal:

```sh
uv run --env-file .env uvicorn hr_intelligence_platform.backend.main:app --reload --no-access-log
uv run --env-file .env uvicorn hr_intelligence_platform.frontend.auth_server:create_login_app --factory --host 127.0.0.1 --port 8502 --workers 1 --no-access-log
uv run --env-file .env streamlit run src/hr_intelligence_platform/frontend/streamlit_app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true --client.showErrorDetails none --browser.gatherUsageStats false
```

Open http://localhost:8501 and select **Sign in**, or go directly to
http://localhost:8502/login. Enter the administrator-provisioned employee ID and
password. Employee IDs use 3–32 uppercase letters, digits, underscores or hyphens.
Names are profile information. Users cannot choose their role or tenant at login.

## Provision a synthetic test account

Run this locally after migrations, with your deployment login available privately:

```sh
uv run --env-file .env python -m hr_intelligence_platform.backend.adapters.provision_employee --test-account
```

This creates `TEST-EMP-001`, named **Synthetic Test Employee**, with the
`hr_manager` role in a newly generated isolated tenant. It has document read/write
and report read capabilities, but no access to existing company data. The command
creates a random password and saves credentials to the private temporary file
whose path it prints. Open that file locally; do not paste it into logs or chat.
The file is readable only by its owner. A duplicate employee ID fails without
overwriting an existing password or membership. No universal test password exists.

## Provision an approved employee

Use a company tenant UUID assigned by your administrator, never one submitted by
the sign-in form. The command prompts for a password twice without echoing it.

```sh
uv run --env-file .env python -m hr_intelligence_platform.backend.adapters.provision_employee --employee-id EMP-001 --name 'Example Employee' --role employee --tenant <approved-tenant-uuid>
```

Passwords must contain 15–128 characters. The `employee` role grants document and
report reads; `hr_manager` also grants document writes. Actual document ACLs and
reporting restrictions still apply. Provisioning atomically creates the account,
identity membership, and metadata-only audit event. It uses the deployment login;
runtime logins cannot provision or modify accounts or permissions.

## Security and operation

Argon2id hashes readable passwords using the maintained library's default
parameters. Unknown accounts perform dummy password verification. The broker
limits each employee ID to five attempts per 15 minutes, all IDs to 20 attempts
per minute, and concurrent password checks to two. Successful attempts count
toward these limits. One login-service process/replica is required; restarts clear
its attempt counters and browser sessions. Production ingress must also enforce
persistent network-level rate limits and request timeouts. Employee-ID guessing
can cause temporary denial of login for that ID; monitor and mitigate at ingress.

The browser form requires an exact Origin and a single-use CSRF challenge.
Request bodies are bounded to 4096 bytes. Cookies are HttpOnly and SameSite;
HTTPS cookies use Secure and the host-only prefix. Plain HTTP is allowed only for
loopback development. The internal token exchange requires the separate service
secret and returns no-store responses. Passwords, tokens and request bodies are
excluded from logs, tracing and validation errors. Keep access logs disabled.

A browser cookie holds a random broker handle. The server holds its API token in
memory; PostgreSQL stores only its SHA-256 digest, with a one-hour expiry. Every
API call checks that digest, expiry, current account activity and current
membership, then applies existing capability and object checks. Logout deletes
the digest before discarding the broker mapping. Disabling an account or revoking
membership takes effect on the next request, including citation reads and polls.
Forced RLS protects account and session bootstrap lookups, with transaction-local
settings reset when the connection returns to the pool. SQL values are bound.

Administrators disable accounts with `active=false` or revoke their existing
identity membership. For password resets, an administrator must set a newly
generated Argon2id hash and delete that employee's sessions in one transaction;
there is no public self-service recovery or registration endpoint. Expired session
rows are unreadable to runtime clients; a deployment administrator should
periodically delete them using `expires_at <= clock_timestamp()`. For a wider
release, add a separately reviewed password-reset and expired-session cleanup
workflow. No automatic permission escalation or account overwrite is provided.

## Verification

```sh
uv run --locked pytest -q tests/unit/test_employee_login.py
# With explicitly approved isolated test PostgreSQL and role configuration:
uv run --locked pytest -q tests/integration/test_employee_login_database.py
uv run --locked pytest -q
```

No eval needed because this change affects identity and sessions, not LLM behavior.

## Verification evidence — 2026-12-03

Verified with generated credentials on a new isolated PostgreSQL 17/pgvector
container. No existing application database or `.env` was read or modified.
The full macOS regression run passed 1,420 tests; its 25 platform-specific skips
all passed in the existing Linux test image with the pinned tokenizer mounted
read-only. The subsequently added CLI provisioning test passed in the focused
57-test follow-up run. In total, all 1,446 distinct tests passed across those runs:
1,120 unit/contract checks and 326 integration checks. No failures remain.
`uv pip check` and `git diff --check` passed. Existing upstream deprecation warnings
remain. No paid model calls or evals were run. Demo health, readiness, login form
and frontend endpoints all returned HTTP 200.

## Browser form origin correction

The employee login page uses `Referrer-Policy: same-origin`. Browsers serialize
HTML form submissions with `Origin: null` under `no-referrer`; that conflicts
with the required exact-origin check and causes an immediate 403 even for valid
credentials. The Fetch standard defines this behavior at
https://fetch.spec.whatwg.org/#origin-header.

The correction preserves the origin on same-origin form submissions while
withholding cross-origin referrers. It does not accept null/missing origins,
disable CSRF, or change password verification. Regression checks cover the policy,
foreign/missing/null origins, absent cookies and replayed challenges. An isolated
headless Chrome reproduction confirmed both the original failure and corrected
origin behavior using synthetic input without accessing any user browser profile.
After restarting the login service, open a fresh `/login` page; an old form cannot
be reused because pending challenges live in the login process's private memory.
