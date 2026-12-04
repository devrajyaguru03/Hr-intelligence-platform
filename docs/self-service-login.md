# Self-service login

Each visitor can create a private workspace without administrator approval.
Create account asks for company, name, email, a 15–128 character password, and
optional job role. Sign in uses email and password. Existing provisioned accounts
can continue to use employee ID. Company labels and job titles grant no access
to other accounts or existing company reporting data. Email is an identifier;
mailbox ownership is not verified by this release.

## Setup

Apply ordered migrations through 0012 using the existing deployment procedure in
[migrations.md](migrations.md). Do not give the deployment credential to the API.
Privately configure these nonsecret settings and the existing role-scoped database
credentials and enabled model/document settings:

```dotenv
HR_AUTH_MODE=employee
HR_SELF_SERVICE_ENABLED=1
HR_API_URL=http://localhost:8000
HR_LOGIN_PUBLIC_URL=http://localhost:8000
HR_FRONTEND_URL=http://localhost:8501
```

Supply HR_LOGIN_SERVICE_SECRET privately to FastAPI and Streamlit. Start FastAPI
with one worker and access logging disabled, alongside Streamlit using the
existing Streamlit command. The separate login-service process is unnecessary
when HR_SELF_SERVICE_ENABLED=1.

```sh
uv run uvicorn hr_intelligence_platform.backend.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

For staging, use one HTTPS website hostname with /login and /signup routed to
FastAPI, and Streamlit at the website root. Allow /internal/session and
/internal/logout only from the trusted Streamlit server. Its service credential
is still required. Configure persistent ingress rate limits and timeouts. Keep
API and database networking private and database TLS certificate verification on.
The signup and login password operations share two concurrent hashing slots and
a limit of twenty submissions per minute per process. Login also applies its
existing per-identifier limit. Restarting the process clears browser sessions
and these in-memory attempt counters. Pilot deployments require one replica.

Registration writes membership, account, profile and metadata audit in one
transaction. Duplicate emails produce the same public continuation response as
new accounts. Passwords use Argon2id. Tokens remain server-side and database
sessions contain only hashes. Cookies on HTTPS are Secure and HttpOnly. One-use
form challenges and exact origin checks protect signup and login. Public form
errors exclude submitted fields and provider/database diagnostics.

Account signup does not automatically authenticate the new account. The
continuation page leads to sign-in. Password recovery and email verification
are not implemented. No existing account is overwritten or transferred.

## Recovering from signup or sign-in failures

Revision 0012 corrects generated account IDs to use uppercase hexadecimal digits,
matching both the database constraint and the sign-in account validator. It leaves
existing accounts and applied migration checksums unchanged. Failed registration
transactions created no account; those visitors must create an account again
after the deployment operator applies the correction.

With the deployment credential already supplied privately in the process
environment, run the existing migration command from the repository root:

```sh
uv run --locked python -m hr_intelligence_platform.backend.adapters.migrations
```

Restart FastAPI and any separate login service, reopen the form, create the
account, then sign in with the same email and password. Never give the migration
credential to FastAPI or Streamlit. Readiness now requires revision 0012.

Both forms show a reference ID on failure. For unexpected failures, protected
operator logs contain an `employee_auth_unavailable` event with the operation,
stage and matching reference. They omit submitted fields, credentials, SQL and
exception details. A stage such as `email_authentication` identifies the failing
operation without asserting whether an account exists. Database outages, missing
migrations and audit failures continue to deny access. Do not disable RLS, audit,
password verification or form-origin checks to bypass an unavailable response.

## Pending validation

Focused local verification is recorded below; broader release validation remains
pending. Final validation must cover duplicate/concurrent signup rollback, isolated tenant
creation, malicious/oversized form input, CSRF replay, failed passwords, login and
signup throttling, session expiry, revoked membership, old employee IDs, API
mount startup/shutdown, readiness and non-leakage in logs/errors. Run the existing
health and connector regressions and actual-login RLS integration suite with
approved disposable infrastructure. No eval needed because signup and login do
not change LLM behavior.

For the correction, also validate upgrading an existing revision-0011 database,
fresh installation, uppercase generated IDs, signup followed by email sign-in,
unchanged existing employee sign-in, rollback of failed registration, safe
reference-only errors and metadata-only failure logs for both forms.

## Focused local verification — 2026-12-04

Applied revision 0012 to the local database using the deployment runner and
restarted the API to load the updated code. Live HTTP checks using generated
synthetic accounts passed: health and readiness (200), signup form and submission
(200), wrong password rejection (401), foreign origin rejection (403), successful
sign-in (303), frontend redirect destination (200), authenticated session lookup
(200), logout (200) and rejection of the revoked session (401). Error pages
included a reference ID and excluded the submitted email and password. Generated
passwords and tokens stayed in process memory; synthetic workspaces remain in the
local database with their verified sessions logged out.

The focused pytest run passed 59 checks and found one stale expected migration
list. After updating it to include revisions 0011 and 0012, the affected check
passed on rerun: 60 distinct checks passed across `test_employee_login.py`,
`test_health.py`, `test_readiness_and_errors.py` and `test_migration_runner.py`.
Existing upstream LangSmith deprecation warnings remain. The full regression and
isolated-database integration suites were not run. No LLM eval was needed or run.

Saved conversations and follow-up context belong to the next issue. Current
questions remain independent and previous chats do not load after sign-in.
