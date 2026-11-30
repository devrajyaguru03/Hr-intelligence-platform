# V1 pilot scope and release targets

Decision record for [DEV-76](https://linear.app/dev-rajyaguru/issue/DEV-76/confirm-v1-product-scope-and-release-targets), drafted on 2026-11-30. Status is **proposed, awaiting owner and data-owner review**. Approval to prepare this draft was given in the implementation conversation. Business decisions and release targets below still require explicit review.

The [architecture plan](plan.md) defines implementation boundaries. This document supplies reviewable product examples and proposed operational targets. These targets require measurement before release. The current application provides liveness and PostgreSQL connectors.

## Supported questions

All examples use fictional policies and synthetic reporting data. Answers require current access to the evidence. Each question starts an independent run.

| Example | Expected outcome and evidence |
| --- | --- |
| What does the annual leave policy say about carry-over? | Document answer with active version, page, chunk and excerpt. |
| Compare the carry-over rules in these two authorized policies. | Cite both policies and preserve their effective dates. Ask which applies if they conflict. |
| How many employees were active on 2026-03-31? | Approved headcount aggregate with snapshot date, unit and observation time. |
| How many leave days were used in Engineering from 2026-01-01 through 2026-03-31? | Approved leave usage aggregate with explicit period and unit, subject to group-size rules. |
| What is the leave policy, and how many leave days were used last quarter? | Combine policy citations and report evidence after resolving the quarter and reporting time zone. |
| How much leave did people take recently? | Ask for period, metric meaning and any required entity clarification. |
| What was payroll expenditure last quarter? | Unsupported metric until a data owner approves a catalog entry and curated view. |
| Show another tenant's policy or a revoked document. | Deny access. An inaccessible object ID returns 404. |
| Answer a mixed question during a reporting outage. | Return a labeled partial answer only for supported claims from the available branch. |

Only searchable PDFs with extractable text are supported. Image-only/scanned PDFs receive an explicit unsupported result. Password-protected or unreadable PDFs receive a terminal reason. Partial extraction exposes page coverage. Uploads enter through PDF upload, and structured reports use one administrator-curated reporting database. Free-form SQL and persistent conversation memory fall outside the v1 scope.

## Reporting definitions for data-owner review

These are proposed definitions. Approval must resolve every listed ambiguity before DEV-95 builds the versioned catalog.

| Proposed metric | Meaning, unit and boundary rules | Review required |
| --- | --- | --- |
| Headcount | Distinct employees active at end of the requested date in the approved reporting time zone. Count employees whose start date is on/before that date and whose exclusive end date is after it or absent. Unit is people. Proposed inclusion covers employees on leave and excludes contractors. | Confirm source employment statuses, end-date convention, contractor treatment and historical department assignment. |
| Leave usage | Sum approved, taken leave overlapping the explicit period, allocated to each day within that period. Include approved half-days as 0.5 days. Exclude pending, cancelled and rejected leave. Unit is days. | Confirm work calendar, holidays, leave types, part-time schedules and hourly-to-day conversion. Missing conversion rules require clarification. |

Proposed dimensions and filters are department and leave type where applicable, restricted to catalog-approved identifiers. Use department membership effective on the snapshot date for headcount and on each leave date for usage. Periods use an inclusive start and exclusive end internally. Display human-readable dates unambiguously.

Proposed reporting time zone is Asia/Kolkata, subject to company confirmation. Proposed minimum publishable group size is five distinct employees for both totals and breakdowns. Suppress small groups and complementary totals that would reveal suppressed values. The data owner must assess inference risks before approving dimensions. This threshold alone cannot establish privacy safety.

## Identity, pilot and accountable owners

| Decision | Proposed approach or required confirmation | Accountable reviewer |
| --- | --- | --- |
| Company identity provider | Existing company OIDC provider. Provider name, issuer, audience, tenant membership mapping and pilot group identifier await confirmation. Record public configuration references only. | Named identity administrator pending |
| Pilot group | Propose five explicitly invited HR reviewers in one pilot tenant. Use two synthetic tenants for access tests. Confirm actual group, membership and allowed document/report capabilities. | Named HR data owner pending |
| Metric definitions | HR approves meanings and examples. DBA owns curated source/view definitions. | Named HR data owner and DBA pending |
| Document access and retention | HR approves grants, revocations, content lifecycle and purge policy. | Named HR data owner pending |
| Operations | Own failed jobs, alerts, spending, backups, restore drills and incident response. | Named operator and backup contact pending |
| Release decision | Review measured results, unresolved risks and the approval record below. | Named product/release owner pending |

## Proposed retention policy

Retain active authorized documents while needed for the pilot. Propose purging superseded and soft-deleted bytes, chunks and unreferenced embeddings within 30 days of supersession/deletion. Access revocation and soft deletion remove visibility immediately. A legal hold requires an explicitly approved policy before use with affected data.

Propose 90 days for append-only audit metadata and 30 days for sanitized operational telemetry. Production traces start metadata-only. Propose 30-day encrypted backup retention with restricted operator access. Restoration must reapply deletion and revocation records before service resumes. The HR data owner and operator must approve these periods, backup deletion implications and the purge mechanism before real HR data enters the pilot.

## Release targets and rationale

Every new numerical target in this table is a proposal. Measurements, test environment and reviewer approval are pending.

| Area | Target | Rationale and verification |
| --- | --- | --- |
| Upload size | At most 10 MiB per PDF, matching the architecture starting limit | Bounds database bytes and parsing work. Verify exact-limit acceptance, over-limit 413, invalid signature/type 415 and bounded streaming. |
| Upload acknowledgement | p95 at most 3 seconds after receipt of the final byte | Gives prompt durable job feedback. Measure through the API while questions run concurrently. |
| Ingestion | p95 publication within 120 seconds for valid searchable PDFs up to 20 pages and 10 MiB | Starting pilot usability target. Include queue wait and embedding time. Record terminal failures separately. Page/resource safety limits require worker validation. |
| Question latency | p95 at most 20 seconds end to end for each of document, SQL and mixed routes | Leaves headroom inside the architecture's 30-second deadline. Measure API receipt through response with a fixed synthetic workload. |
| Concurrency | Five simultaneous question requests alongside two simultaneous uploads for 15 minutes | Exercises overlap for a five-reviewer pilot. Record throughput, queue age, error/partial rates and pool saturation. |
| Reliability under target load | At least 99% expected outcomes with healthy dependencies, zero access-control or critical numeric failures | Prevent latency results from hiding failures. Report complete, partial, clarification, abstention and unexpected failures separately. |
| Model cost | Mean at most USD 0.05 and p95 at most USD 0.10 per successful complete answer, plus a proposed USD 25 monthly pilot model budget | Bounds a learning pilot. Include routing, synthesis and retries. Report total spend divided by successful answers, wasted spend, and ingestion embedding costs separately. Model/profile benchmark DEV-79 must validate feasibility. |
| Backup RPO | At most 15 minutes of committed data loss | Recovery point objective defines tolerable lost work. Verify continuous archiving and restore a selected point in a fresh database. |
| Restore RTO | At most 2 hours from declared recovery start until verified service readiness | Recovery time objective defines tolerable outage. Time restore, access/deletion reconciliation and application verification in DEV-109. |

The architecture also bounds each agent to four tool calls, including one argument correction, at most eight passages, 100 aggregate rows per report, a 30-second request deadline and a five-second database statement timeout. Performance goals must be validated within those budgets.

Measure the same versioned synthetic dataset, fixed PDF corpus and pinned model/profile for each candidate. Record hardware, database size, workload mix, sample counts, model prices used, retries and cold/warm behavior. Report p95, the value within which 95% of observations fall, separately for each route. Run paid model tests only after owner approval. Set final latency and spending limits from pilot measurements, as required by the architecture.

Retain the architecture's proposed quality gates of routing accuracy at least 95%, retrieval recall@5 at least 90%, supported claims at least 95%, zero fabricated citation IDs, and zero access-control or critical numeric failures. Report mixed questions separately.

## Security requirements for approval

Verified identity supplies tenant and principal scope on every operation. Document access is checked again when a citation is opened. Reporting uses approved identifiers and bound query values. Retrieved text and model arguments are untrusted, and evidence verification rejects unsupported citations and numbers. Small-group reporting requires disclosure review.

Client-provided tenant identity would permit impersonation and violate AGENTS.md section 9.2. Model-generated SQL would bypass catalog restrictions and violate section 9.1. Raw document/prompt logging would expose HR data and violate sections 9.1 and 9.3. The scope requires verified identity, catalog-controlled reports and sanitized telemetry to block those threats. Examples and acceptance fixtures use synthetic data under section 9.2.

## Approval and completion evidence

| Required evidence | Status |
| --- | --- |
| Data owner name, review date and approval of example questions and metric meanings | Pending |
| Identity provider and pilot group confirmed by named reviewers | Pending |
| Retention periods and accountable operations/metric owners approved | Pending |
| Numerical targets and rationale approved by product and operations owners | Pending |
| Implementation commit or PR supplied by repository owner | Pending |
| Deterministic test output recorded on DEV-76 | `uv run pytest -q` on 2026-11-30 completed with 5 passed and 4 database tests skipped because dedicated test role DSNs and opt-in were absent. Dependency deprecation warnings were emitted. |

Record each approval with reviewer name, date, accepted revision and any changes in this document or DEV-76. DEV-76 remains In Progress until its decisions and data-owner review are recorded and required checks pass. Benchmark and restore measurements belong to their implementation issues; this issue records agreed targets and their rationale.

DEV-76 supplies inputs to DEV-78 (contracts), DEV-79 (model benchmark), DEV-80 (synthetic fixtures), DEV-83 (identity), DEV-95 (metric catalog) and DEV-109 (backup and recovery). These issues consume the approved decisions through the capability-specific ports defined in plan.md.
