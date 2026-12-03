# Complete user journey verification — DEV-103

DEV-103 is **Pending** until the deployed browser checks below have recorded
results. Automated screen/database checks do not establish that a deployed OIDC
provider, HTTPS ingress, WebSocket connection or real model provider works.

## Automated coverage

`tests/integration/test_user_journeys.py` connects actual Streamlit widgets to
`ApiClient`, the FastAPI routes, database-backed identity membership, real SDK
agents, question graph, evidence verification and restricted PostgreSQL readers.
Uploads use the real job store, worker graph, Linux resource-limited PDF parser
and Google tokenizer. No PDF passages are inserted directly into search storage
by this journey harness. Each test gets a fresh database and private sessions.

The HTTP transport is in-process. Token verification, routing, chat responses,
synthesis selections and embedding vectors are controlled synthetic test doubles;
they make no provider requests. These tests check application wiring and security
enforcement, not model relevance, model quality, browser networking or live login.
The existing provider protocol and agent contract tests remain complementary.

| Journey | Assertions |
| --- | --- |
| Upload to cited answer | Upload widgets create one durable job, repeated submission retains it, worker publishes chunks, polling displays readiness, answer cites the uploaded version/page. |
| Two tenants | Aster returns 12 leave days; Birch returns 24. Foreign job reads, page reads and document revisions return generic 404 errors with support references. |
| Replacement | A failed replacement preserves the earlier readable version. A queued replacement leaves it readable until publication; publication switches citations to the new version and 18-day policy. Old page navigation returns 404. |
| Revocation | Opening a retained citation rechecks database ACLs, removes the stale answer and shows a generic error. A later question abstains; the other tenant remains usable. |
| Reporting and mixed answers | Tenant totals are exactly 6 and 7 people for January 2026. Mixed answers contain both evidence types, period and units. Separate screen sessions retain separate results. |
| Provider failure and recovery | A failure inside the SQL agent's model boundary produces a labeled partial answer with document evidence only, safe retry guidance and a run reference. Recovery restores both sources. |
| Identity failure | Revoked membership clears retained answers. Missing and rejected synthetic tokens return 401 with correlation IDs. Live expiry/signature validation is covered separately by authentication tests. |
| Terminal worker failures | Actual image-only, malformed and encrypted PDFs end in failed status, show a job reference and a specific next step, and never become answer evidence. |

`tests/unit/test_frontend_views.py` additionally checks all five public terminal
failure reasons, stops polling terminal jobs, and checks partial-answer guidance.
Messages are selected from fixed text using validated reason codes. Raw provider
errors, credentials, model responses and database diagnostics are never used as
screen messages. A provider failure is synthetic; it is not a real outage.

## Repeat the automated checks

Use the locked dependencies on Linux with PostgreSQL 17 and pgvector. Follow
[database authorization](database-authorization.md) for the isolated test server,
deployment login and four distinct runtime-role connection settings. Never point
the test suite at a company or production database. The integration fixtures
create and remove randomly named test databases; the server must be disposable.

Provide configuration privately through the process environment; do not load or
print `.env` files. Set `HR_RUN_MIGRATION_TESTS=1`, and also `HR_RUN_DB_TESTS=1`
when running connector regressions. Provision the checksum-verified local Google
tokenizer described in [PDF extraction](pdf-extraction.md), setting
`HR_TEST_TOKENIZER_PATH` for integration checks. The tokenizer is a public static
asset; no model key or paid service is required.

```sh
uv run --locked pytest -q tests/unit/test_frontend_views.py
uv run --locked pytest -q tests/integration/test_user_journeys.py
uv run --locked pytest -q
```

The five journey cases deliberately skip outside Linux because parsing requires
Linux resource limits. Skips do not satisfy DEV-103. Run these checks on Linux
and retain the pytest counts, platform, Python version, source revision and
lockfile revision. A full regression run can cover unit, integration and contract
categories together without redundant executions. No eval needed because this
issue changes screen guidance and test coverage, not prompts or LLM behavior.

## Deployed browser verification

Only use an owner-approved staging deployment and fictional content. Obtain its
UI/API origins and confirm the API, login broker, worker and database use the
same source revision. Follow [Streamlit setup](streamlit.md), including HTTPS,
private API access and server-side token storage. Use normal company-provider
login; never install the test verifier or scripted models in that deployment.

An identity/data administrator must provision two synthetic tenant memberships
with document read/write and reporting read capabilities. Use separate browser
profiles so the login cookie and server session do not overlap. Seed approved
synthetic reporting sources with 6 employees in tenant A and 7 in tenant B,
hired on 2026-01-01 with no end date. Do not use real employee records. Administrative
fixture setup and ACL revocation must stay outside runtime application logins;
never grant those logins permission to edit memberships or reporting sources.

Real embeddings and chat calls incur provider usage. Obtain explicit approval for
the model-call budget before executing this checklist; implementation approval
alone does not authorize paid provider runs.

1. Sign in to tenant A. Upload
   `evals/datasets/two_tenant_v1/pdfs/aster_leave_v1.pdf` through Documents.
   Record document/version/job IDs. Wait for complete status and nonzero indexed
   chunks. Rerun the screen and confirm the job remains visible.
2. Ask “How much annual leave do employees receive?” using document sources.
   Verify 12 days, the uploaded version and the correct one-based page. Open its
   authorized page and compare the quotation against the synthetic PDF.
3. In tenant B's separate profile, upload `birch_leave_v1.pdf`, then ask the same
   question. Verify 24 days. With tenant B's authenticated API session, attempt
   tenant A's known job and page URLs and revision upload; expect 404, generic
   text and a correlation ID, without tenant A's excerpt. Never copy tokens into
   URLs, screenshots, command history or the evidence record.
4. In each profile ask “What was headcount on 31 January 2026?” using SQL sources.
   Verify 6 and 7 people respectively, period and observation time. Then ask the
   leave-policy and January headcount question using both sources; verify both
   evidence sections without merging either tenant's results.
5. In tenant A upload `malformed.pdf` as a revision of the original document.
   Confirm failure with safe instructions. Ask again and verify the previous
   12-day version is still readable. Next upload `aster_leave_v2.pdf` as a revision;
   verify the earlier version until publication, then the 18-day version. The
   earlier citation must become unavailable once the new version is published.
6. Retain an answer with a current citation. Have the administrator revoke its
   document ACL in the isolated staging database. Open that citation: expect
   “Item unavailable”, no stale answer, and no retained page text. Ask again:
   expect insufficient evidence. Confirm tenant B still works.
7. Upload `image_only.pdf` and `encrypted.pdf`. Confirm terminal reasons, page
   coverage when available, safe next steps, a job reference and stopped polling.
8. In an approved isolated staging test configuration, inject a SQL model-provider
   failure without changing permissions, disabling TLS or exposing real errors.
   A mixed question must show a partial answer, only document evidence, retry
   guidance and a run reference. Restore the provider and verify a complete
   result. Do not disrupt a provider used by other users. If independent branch
   fault injection is unavailable, record this step as blocked rather than
   counting a different failure as equivalent.
9. Revoke tenant A's membership and submit another request. Confirm safe denial
   and removal of retained results. Sign out, sign in again after restoring the
   synthetic membership, and confirm that previous answers/jobs do not return.
   Check that missing/expired authentication is denied through the actual API.

## Evidence record

Keep only synthetic screenshots and content-free operational evidence. Disable
HTTP body, cookie, authorization-header, callback-query and raw prompt logging.
Do not export an unsanitized HAR or model trace. Record sanitized correlation,
run/job/version IDs, assertion outcomes and timestamps rather than credentials.

| Field | Recorded value |
| --- | --- |
| Issue | DEV-103 |
| Source revision / owner-created PR | Uncommitted DEV-103 changes over `6d45443a7675002d9d5cef2de2180fbbb3f6741f`; owner commit/PR reference pending |
| Platform / dependency lock | Linux, Python 3.14.10; lock SHA-256 `bbd3e9ae19ae9d64822fbb1984690212e0563285d02bca098fc26bdf95344840` |
| Automated focused results | See verification results below |
| Automated full regression | 1,397 passed; zero failed; zero skipped |
| Deployed UI / API origins | Not supplied |
| Deployed revision / test identities | Not supplied; record pseudonymous labels only |
| Paid synthetic provider budget | Not approved |
| Browser steps 1–9 | Not run |
| Sanitized screenshots / operational evidence | Not collected |
| Completion assessment | Pending deployed verification |

For each deployed step record: UTC timestamp, synthetic tenant label, expected
result, observed result, pass/fail/blocked, safe reference IDs and any sanitized
artifact link. Record the operator and approved fault-injection method for step 8.
The owner supplies the implementation commit or PR link; the coding agent does
not create branches, commit, push or open pull requests.

## Verification results — 2026-12-03

The initial Linux/Python 3.14 focused run passed 22 checks: five connected journey
cases and 17 screen tests. The strengthened connected journey run then passed
all five cases. The final full Linux/Python 3.14.10 regression ran through
`uv run --locked --no-sync pytest -q` and passed **1,397 tests, zero failures and
zero skips** in 62.18 seconds:

- Unit: 1,037 passed.
- Integration: 331 passed, including all five new connected journeys and the
  existing Linux parser, database authorization and connector checks.
- Contract: 29 passed.
- Regression: all 1,397 checks above, including `/health`; no duplicate category
  executions were needed for the final assessment.

`uv pip check` verified all 144 installed packages, and `git diff --check` passed.
No dependency, migration, API contract, prompt or model configuration changed.
No linter/type checker is configured, and none was added. Existing upstream
LangSmith/DeepEval deprecation warnings and pytest's JUnit `record_property`
compatibility warning remain; they did not skip or fail checks.

The existing dependency-only Linux image was reused. Repository source directories
were mounted read-only, without `.env` files or `.git`. PostgreSQL 17/pgvector
ran in a separate disposable container with generated credentials; it was removed
after each run. The owner's existing PostgreSQL container was not modified.
These runs used synthetic PDFs and controlled providers without reading owner
secret files. No deployed-browser or live-provider pass is claimed.

Local temporary evidence is available at
`/private/tmp/hr-dev103-results/regression.txt` and
`/private/tmp/hr-dev103-results/regression.xml`. Copy these sanitized results to
the owner's eventual PR or approved evidence store before temporary-file cleanup.
