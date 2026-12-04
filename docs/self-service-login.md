# Self-service login

Each visitor can create a private workspace without administrator approval.
Create account asks for company, name, email, a 15–128 character password, and
optional job role. Sign in uses email and password. Existing provisioned accounts
can continue to use employee ID. Company labels and job titles grant no access
to other accounts or existing company reporting data. Email is an identifier;
mailbox ownership is not verified by this release.

## Setup

Apply ordered migrations through 0011 using the existing deployment procedure in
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

## Pending validation

Implementation is unvalidated. Pytest and evals were not run during development.
Final validation must cover duplicate/concurrent signup rollback, isolated tenant
creation, malicious/oversized form input, CSRF replay, failed passwords, login and
signup throttling, session expiry, revoked membership, old employee IDs, API
mount startup/shutdown, readiness and non-leakage in logs/errors. Run the existing
health and connector regressions and actual-login RLS integration suite with
approved disposable infrastructure. No eval needed because signup and login do
not change LLM behavior.

Saved conversations and follow-up context belong to the next issue. Current
questions remain independent and previous chats do not load after sign-in.
