# Reporting catalog, curated views and compiler (DEV-95 / DEV-96)

The owner approved these v1 definitions and explicitly approved the fixture
totals below as data owner on 2026-12-02. No real HR data is used.
DEV-95 defines reporting semantics and database access. DEV-96 adds the typed
compiler and report execution adapter. The SQL Agent and HTTP reporting endpoint
remain separate work.

## DEV-98 numerical correctness and isolation

Report evidence now includes `catalog_version: "v1"` alongside its original
`spec` (metric ID, inclusive period, dimensions and filters), unit, rows and UTC
observation time. The adapter sets the version from the approved catalog, and
the SQL Agent validates it before accepting evidence. The v1 default preserves
existing Python constructors; unsupported or null versions are rejected during
validation. This adds no endpoint, database migration or dependency.

`tests/reporting_oracle.py` provides an independent Python calculation over a
synthetic ledger, without importing the production compiler, catalog or views.
Its totals are anchored to hand-calculated unit tests, then compared with actual
restricted-role reads in `tests/integration/test_reporting_correctness.py`.
The two tenants deliberately share employee keys but have different totals:

| November 2026 | First tenant | Second tenant |
| --- | --- | --- |
| Headcount at November 30 | 16 people | 20 people |
| Approved leave in November | 25.50 days | 37.00 days |

These are test expectations under the existing approved v1 rules, not new
business definitions. The matrix compares 300 requests across both metrics,
two tenants, five grouping orders, three periods and applicable filters. It
checks exact Decimal values, distinct groups and metric/version/period/unit
metadata, including empty responses. Further tests cover:

- Inclusive period boundaries and exclusive employment-end dates, including
  facts before hire and on/after employment end.
- Valid null employment ends, rejected null leave dates/amounts/status, and
  fail-closed adapter handling of null or zero aggregates.
- Four-person groups with many leave entries: privacy counts distinct people,
  not rows, and suppression happens after filters.
- Identical business-date results under UTC, Asia/Kolkata and Los Angeles
  database session timezones. Sources are already local dates; timestamp
  conversion remains the curated loader's responsibility.
- A real statement cancellation, transaction rollback and caller retry, followed
  by membership revocation. Reads do not retry automatically or reuse evidence;
  each retry binds current scope/settings and checks current database access.

Existing reporting and authentication regressions additionally cover missing
capabilities, foreign principals, revoked access, SQL-injection filter strings,
expired/missing identity, safe errors and audit events. These tests use synthetic
records and disposable databases; no real HR data or application secrets.

Run offline checks with:

```sh
uv run --locked --no-sync pytest -q tests/unit/test_reporting_oracle.py tests/unit/test_report_compiler.py tests/unit/test_sql_agent.py
```

For database checks, first obtain approval to use an isolated PostgreSQL 17 +
pgvector server. Supply private generated test-role settings as described in
[database authorization](database-authorization.md), without loading `.env`:

```sh
uv run --locked --no-sync pytest -q tests/integration/test_reporting_correctness.py tests/integration/test_reports.py tests/integration/test_reporting_catalog.py tests/integration/test_sql_deep_agent.py
uv run --locked --no-sync pytest -q tests/unit
uv run --locked --no-sync pytest -q -m integration
uv run --locked --no-sync pytest -q
```

No new eval needed because DEV-98 checks deterministic reporting arithmetic,
metadata and isolation; it changes no prompt, routing or answer generation.
The existing offline SQL Agent enforcement dataset can also be rerun without a
judge or network calls using `pytest -c evals/pytest.ini
evals/test_sql_agent_eval.py -k offline`. Keep DeepEval dotenv/legacy-keyfile
loading and telemetry disabled as required by that runner. Live model selection
evaluations remain separate and require approval before running.

### DEV-98 verification evidence — 2026-12-02

DEV-98 is Complete. Verification used a disposable loopback-only PostgreSQL 17 +
pgvector container with generated private credentials, actual restricted runtime
logins and the non-bypass migration role. The application database and owner
secrets were not used. Test databases and the disposable container were removed.

| Check | Passed | Failed | Skipped |
| --- | --- | --- | --- |
| Four focused reporting/SQL integration files | 58 | 0 | 0 |
| Unit suite | 713 | 0 | 0 |
| Integration suite on macOS | 277 | 0 | 20 Linux-only |
| Full regression suite, including `/health`, on macOS | 1040 | 0 | 20 Linux-only |
| All 20 skipped parser/pipeline cases rerun in Linux | 20 | 0 | 0 |
| Existing offline SQL Agent evaluation gates | 9 | 0 | 0 |

All required cases passed across the two platforms. The 24 live SQL evaluation
cases were deliberately deselected; no paid model or judge calls were made.
Existing upstream LangSmith/DeepEval Python deprecation warnings remain.
`git diff --check` passed. No linter or type checker is configured; none was
added. No dependency, schema, commit, push or Linear-status changes were made.
The existing privacy-inference and source-curation risks below still apply.

## Definitions

| Catalog field | Headcount | Leave usage |
| --- | --- | --- |
| Metric ID | `headcount` | `leave_usage` |
| Catalog version | `v1` | `v1` |
| Unit | `people` | `days` (decimal, never rounded to an integer) |
| Period | Inclusive start/end; snapshot at end | Inclusive start/end by leave date |
| Rule | Hired on/before end; employment end absent or after end | Sum approved day fractions while employed on the leave date |
| Timezone | `Asia/Kolkata` | `Asia/Kolkata` |
| Groupings | Department, location, both, or total | Department, location, both, or total |
| Equality filters | Department, location | Department, location, leave type |
| Minimum group | Five distinct active employees | Five distinct employees with matching approved leave |

`ended_on` is the **first date no longer employed**. A hire on November 30 counts
for a November 30 snapshot; an employment end on November 30 does not. Rejected
and cancelled leave never contributes. Unknown filter values match no rows.
Suppressed and empty groups both return no row, never an invented zero.
String filters are exact, case-sensitive, trimmed text, at most 128 characters.
The catalog validator rejects duplicate/unknown dimensions and filters. Periods
are mandatory and reversed dates are rejected. Request tuples are bounded to
two dimensions and three filters.

## Curated source contract

Apply migration 0009 with the existing non-superuser, non-bypass migration login
using the [migration runbook](migrations.md). Readiness now requires revision 9.
Never edit an already applied migration. No production source records are seeded.

An authorized DBA loads `reporting.employees` and `reporting.leave_days` from
reviewed HR sources. Runtime logins cannot insert or change facts. Employee IDs
are pseudonymous tenant-scoped UUIDs. Names, emails, salaries and document text
are absent. Composite foreign keys prevent another tenant's employee reference.

The v1 source holds one employment interval and curated department/location
assignment per employee. Groupings use that assignment, including for historical
leave: they do **not** reconstruct transfers or rehire history. Loaders must
reject or normalize unsupported histories rather than silently misclassify them.
Historical assignments and multiple employment episodes need a separately
approved effective-dated source design before reporting such data.

Leave facts hold one normalized daily allocation per employee/date, with one
leave type and 0 < days <= 1. Split requests must be reconciled upstream; do not
round excess allocations or silently discard a second type. Date, status, text
length and tenant references are checked in PostgreSQL. Import review must check
source completeness, timezone conversion and duplicate reconciliation.

## View security and invocation contract

Only `hr_reporting` receives SELECT on `reporting.headcount_v1` and
`reporting.leave_usage_v1`. It cannot read either source table or employee IDs.
Views explicitly use `security_barrier=true, security_invoker=false`. Their owner
is `hr_migrator`, which must remain non-superuser and NOBYPASSRLS. Both source
tables have ENABLE and FORCE ROW LEVEL SECURITY. Owner policies admit only the
current tenant and a matching, unrevoked membership with `reports:read`.
Membership policies expose only that same authorized membership to the owner.
Revocation and capability removal apply on the next read at READ COMMITTED.

These choices follow PostgreSQL's documented [view permission and RLS
semantics](https://www.postgresql.org/docs/17/sql-createview.html). Invoker views
would require source grants to the reporting login; owner views without forced
RLS could bypass the tenant boundary. Neither shortcut is used.

The report adapter uses `PostgresConnector.transaction` with a
verified tenant/principal, then binds **all five** reporting settings via static,
parameterized `set_config(..., %s, true)` calls in that same transaction:

| Setting | Value |
| --- | --- |
| `reporting.start_date` | ISO `YYYY-MM-DD` |
| `reporting.end_date` | ISO `YYYY-MM-DD` |
| `reporting.department` | Validated equality value, or empty for no filter |
| `reporting.location` | Validated equality value, or empty for no filter |
| `reporting.leave_type` | Validated equality value, or empty for no filter |

The date helper is SECURITY INVOKER with a fixed search path; missing, malformed,
infinite or reversed dates yield no rows. Filters are literal comparisons before
aggregation. Nonempty leave-type filtering on headcount returns no rows.
No tenant or principal comes from these report arguments. Transaction-local
settings clear on commit and rollback; never use session-wide setters.

Views produce four grouping levels via CUBE. `department_total=1` means that
dimension is rolled up; `0` means grouped. The same applies to `location_total`.
A total-only query selects both flags equal to 1. The compiler selects exactly
one grouping level and never sums rows across grouping levels.
Views emit period, group labels, flags, result and unit only. Their grouping
threshold is calculated after filtering and uses distinct employees, not leave
entry count. The adapter must enforce the plan's 100-row result bound, five-second
statement timeout, safe error mapping and append-only access/denial audit events
before any report execution is exposed to the API or an agent.

`PostgresReportReader` implements the existing `ReportReader` interface. Compose
it with a reporting-role connector and the existing `PostgresAuditWriter` using
an application-role connector. Business logic and agents receive only the port;
they must never receive a connection or compiled execution plan. This change
adds no endpoint, application startup wiring, database migration or dependency.

`compile_report(scope, spec)` revalidates typed requests, checks the catalog, and
selects one of two static view statements. Grouping flags are bound integers.
No caller controls identifiers, SQL clauses, joins, operators or result limits.
Unknown fields, duplicate fields, unsupported metrics and missing/reversed dates
fail before a reporting transaction opens. NUL text and oversized filters are
rejected. SQL-looking filter text remains a literal parameter and matches only
that exact stored value; rejecting punctuation is not a substitute for binding.

All paths, including ungrouped totals, use privacy-suppressed views and the
connector's read-only transaction with a five-second statement timeout. Results
are ordered by department/location using the C collation. The query fetches at
most 101 rows to detect overflow; up to 100 are returned. A 101st row raises
`ReportLimitExceeded` and returns no partial report. Narrow filters or groupings
before retrying; do not treat overflow as an empty result. Empty and suppressed
groups both remain absent. The adapter validates returned periods, units,
grouping flags, labels and finite numeric results before returning evidence,
with the original spec and a UTC observation timestamp.

Every catalog/read operation records a content-free audit event through the
separate write transaction. A missing local capability records denied access.
Database RLS returns no rows for absent/revoked memberships, indistinguishably
from empty or suppressed results; successful empty reads are audited as allowed
operations without claiming current membership. Audit failures prevent evidence
return. Query errors and timeouts become generic `ProviderUnavailable` failures.
Filters, result values, connection settings and raw exceptions are never logged.

The catalog describes public metric semantics and does not query HR data or
cache authorization. Possession of catalog metadata grants no report access:
every execution independently checks local capability and current database RLS.

## Synthetic fixture totals for data-owner sign-off

The integration fixture creates the same independently scoped ledger in each of
two tenants. Each has five Engineering employees and one Sales employee, all
assigned to Pune and employed throughout November 2026.

| Period / filter | Expected headcount | Expected approved leave |
| --- | --- | --- |
| November 1–30, all | 6 people | 6.00 days |
| November 1–30, Engineering | 5 people | 5.00 days |
| November 1–30, Sales | Suppressed (one employee) | Suppressed (one employee) |
| November 1–30, leave type annual | Unsupported for headcount | 6.00 days |
| November 1–30, unknown location | No row | No row |

Engineering leave: four employees take 1 day each; the fifth takes 0.50 day on
November 15 plus 0.25 on November 1 and 0.25 on November 30 = 5.00 days.
Sales contributes 1.00 day. Outside-period leave and cancelled/rejected entries
are deliberately present and excluded. The second tenant must never inflate the
first tenant's totals to 12. A separate boundary case adds four employees: hired
on November 30 counts, hired on December 1 does not, ended on November 30 does not,
ended on December 1 counts; expected total becomes 8 people.

## Checks and remaining risks

Run offline tests with `uv run --locked pytest -q tests/unit/test_metric_catalog.py`.
Run `tests/integration/test_reporting_catalog.py` on the isolated approved server
using the private role settings described in [database authorization](database-authorization.md).
The fixture migrates as the actual deployment login and reads as actual runtime
logins. Coverage includes exact decimals, inclusive dates, group suppression,
filter ordering, injection strings, absent scope, two tenants, revoked access,
pool reuse/rollback, source privileges and cross-tenant foreign keys. Existing
authentication tests cover missing and expired OIDC identity; this issue adds no
authentication route. Run the entire regression suite, including `/health`.

No eval needed because DEV-95 and DEV-96 change deterministic metric definitions,
database views and compilation, not prompts, routing, retrieval or answer generation.
No dependencies were added; no production migration is applied by the tests.

The five-person threshold does not provide differential privacy: comparing
overlapping periods or groups can infer suppressed contributions. Before broader
rollout, seek data-owner review of complementary suppression and query-history
controls. High-cardinality or long-period scans remain bounded by statement
timeouts once invoked through the existing connector; benchmark the real approved
dataset before deployment. Source completeness and business-definition sign-off
remain operational responsibilities.

## Verification evidence — 2026-12-02

DEV-95 is Complete following owner approval of definitions and fixture totals,
implementation review and the checks below. Tests used a fresh disposable
PostgreSQL 17 + pgvector container and generated private credentials. Migrations
ran under `hr_migrator`; access checks used actual restricted runtime logins.
No application database, owner secrets or real HR data was used. The container
and test databases were removed after verification.

| Check | Passed | Failed | Skipped |
| --- | --- | --- | --- |
| Reporting integration file | 23 | 0 | 0 |
| `uv run --locked --no-sync pytest -q tests/unit` | 598 | 0 | 0 |
| `uv run --locked --no-sync pytest -q -m integration` on macOS | 242 | 0 | 20 Linux-only |
| `uv run --locked --no-sync pytest -q` on macOS, including `/health` | 889 | 0 | 20 Linux-only |
| All 20 skipped parser/pipeline tests rerun in Linux | 20 | 0 | 0 |

All required tests executed successfully across the two platforms; there are no
outstanding skipped checks. Host checks used Python 3.15 and the existing locked
environment; Linux parser checks used the existing Python 3.14 test image and
the current whitelisted source. No model calls were made. Existing upstream
LangSmith deprecation warnings remain. No linter or type checker is configured,
and none was added. `git diff --check` passed.

## DEV-96 verification evidence — 2026-12-02

DEV-96 is Complete after owner approval, implementation review, and the checks
below. Tests used a fresh disposable PostgreSQL 17 + pgvector container,
generated private credentials and the actual restricted database logins.
The existing application database was not modified. Temporary test containers
and databases were removed. No owner secrets or real HR data were read.

| Check | Passed | Failed | Skipped |
| --- | --- | --- | --- |
| `uv run --locked --no-sync pytest -q tests/integration/test_reports.py` | 24 | 0 | 0 |
| `uv run --locked --no-sync pytest -q tests/unit` | 650 | 0 | 0 |
| `uv run --locked --no-sync pytest -q -m integration` on macOS | 266 | 0 | 20 Linux-only |
| `uv run --locked --no-sync pytest -q`, including `/health` | 965 | 0 | 20 Linux-only |
| The 20 skipped parser/pipeline cases rerun in Linux | 20 | 0 | 0 |

Every required case passed across the two platforms. Reporting coverage checks
both metrics and all five dimension orderings, filtering before suppression,
literal injection strings, missing permission, revoked membership, foreign
scope, exact decimal evidence, timeout configuration, pooled setting cleanup,
100-row acceptance and 101-row rejection. Offline coverage also checks query
cancellation, malformed results, safe failures and mandatory audit delivery.
Existing authentication regression tests cover missing and expired tokens.
`git diff --check` passed. Existing upstream LangSmith deprecation warnings
remain. No linter/type checker is configured; none was added. No dependencies,
schema changes, model calls, commits or pushes were needed.
