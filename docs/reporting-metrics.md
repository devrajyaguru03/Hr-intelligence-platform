# Reporting catalog and curated views (DEV-95)

The owner approved these v1 definitions and explicitly approved the fixture
totals below as data owner on 2026-12-02. No real HR data is used.
This milestone defines reporting semantics and database access; it does not add
the SQL Agent, report execution adapter, query compiler or an HTTP endpoint.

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

The future report adapter must use `PostgresConnector.transaction` with a
verified tenant/principal, then bind **all five** reporting settings via static,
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
A total-only query must select both flags equal to 1. The future compiler must
select exactly one grouping level and must never sum rows across grouping levels.
Views emit period, group labels, flags, result and unit only. Their grouping
threshold is calculated after filtering and uses distinct employees, not leave
entry count. The adapter must enforce the plan's 100-row result bound, five-second
statement timeout, safe error mapping and append-only access/denial audit events
before any report execution is exposed to the API or an agent.

No read adapter is added here, so there is no new runtime reporting/audit path.
Raw source errors and query contents must never be returned by that future path.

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

No eval needed because DEV-95 changes deterministic metric definitions and
database views, not prompts, routing, retrieval or answer generation.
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
