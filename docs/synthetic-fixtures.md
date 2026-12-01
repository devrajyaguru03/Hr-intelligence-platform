# Versioned synthetic fixtures (DEV-80)

`evals/datasets/two_tenant_v1/` implements the two-tenant test-data foundation
described in `docs/plan.md`. Every company, identity, policy and ledger entry is
fictional. UUIDs are stable test labels, not authentication credentials.

## Files and usage

- `manifest.json`: two tenants, five principals, document versions and SHA-256
  hashes, document ACLs, extraction coverage, employment/leave ledger and a
  duplicate-upload expectation.
- `pdfs/`: eight bounded local PDF assets: Aster's old and current policy,
  Birch's conflicting policy, a revoked policy, a deliberately truncated PDF,
  an encrypted PDF, a raster-only scan and a text/scan PDF with partial coverage.
- `development.json`: 18 cases for building and debugging.
- `held_out.json`: 13 release cases. Do not use these questions or answer keys
  to edit prompts, choose models or tune retrieval. Run them only after freezing
  the candidate; report failures without tuning against them. A new tuning cycle
  needs a fresh held-out revision.

```python
from evals.fixtures import load_fixtures

development = load_fixtures()                 # does not open held_out.json
release = load_fixtures(split="held_out")     # explicit release assessment
```

There is no combined/all split and no directory discovery. The existing
`evals/run.py` provider benchmark continues to use `model_benchmark_v1.json`;
it does not load this corpus or either answer-key split. Shared source documents
are not secret; the question/answer split is a procedural release boundary, not
an operating-system access boundary. Offline integrity tests may inspect both
splits; they must not pass held-out data into prompt tuning or provider calls.

The loader returns frozen Pydantic records and reuses the existing identity,
report-specification and question-status contracts. It rejects unknown fields,
unsafe asset names, escaped/symlinked asset paths, hash mismatches, unknown
references, cross-tenant ACLs, unauthorized expected evidence and inconsistent
routes or extraction coverage. It never reads environment variables, connects
to a database, or calls a model. It is a fixture validator, not runtime auth.

## Reporting answer key

These are fixture semantics for a future versioned metric catalog, not a new
production catalog or reporting API:

- Time zone: UTC; periods include both endpoint dates.
- `headcount`: count employees employed on the period's **last day**. Joining
  and last-working dates are inclusive. No averaging or prorating.
- `leave_usage`: sum approved leave days dated within the period, including
  leave taken by employees who subsequently left. One entry per employee/day;
  fractional days use decimal arithmetic. No names or salaries are stored.
- Tenant-wide aggregates are permitted at a minimum group size of five. Aster's
  single active operations employee in June is suppressed (no numeric evidence).
  No production grouping/filter compiler is added by this issue.

| Tenant / period | Headcount calculation at period end | Leave calculation | Total leave |
| --- | --- | --- | --- |
| Aster / June 2026 | 7 starters - 1 departure on June 15 = 6 | 2 + 1.5 + 0.5 | 4 days |
| Birch / June 2026 | 5 starters; July joiner excluded = 5 | 3 + 1 + 1 | 5 days |
| Aster / July 2026 | 6 continuing employees = 6 | 1 | 1 day |
| Birch / July 2026 | 5 continuing + 1 July 1 joiner = 6 | 1 + 1 | 2 days |

The JSON answer keys contain literal expected values. Tests recompute them
independently from the ledger, so an incorrect hand calculation fails.

## Document and access scenarios

Aster's active leave allowance is 18 days on page 1; its superseded revision
says 12. Birch's active allowance is 24 days on page 1. Travel rules are on
page 2. The revoked Aster document says 99 days to expose accidental reuse.
Document ACL means access-control list: a list of explicit document grants.
Both the tenant and the principal must match; a revoked/missing grant denies
access. A document reader has no report capability; another principal has no
capabilities at all. A separate principal has a revoked document grant.

Each question records the expected route, status, principal, permitted evidence,
metric periods/units, and refusal or clarification reason. `target_version_id`
identifies a requested object for denied/revoked/superseded direct-read tests;
those reads expect 404 and no evidence. Missing/expired identities expect 401.
These HTTP expectations describe future authenticated endpoints; the fixture
loader never represents a client-supplied tenant/principal as verified identity.
For a future runner, missing/expired identity must be configured at the auth
boundary, not passed as a trusted application scope.

Inaccessible evidence is never put into an expected answer. A mixed question
with a failed SQL branch expects a labeled partial answer supported only by the
document branch. The image-only sample is a real PDF image with no text layer.
The mixed text/scan sample exposes coverage `[1]` of two pages, rather than
pretending that extraction was complete. The encrypted sample uses AES-256
with a random, discarded unlock value; no password is stored or required.
Malformed, encrypted and image-only rejection fixtures remain unpublished.

Duplicate submissions of the current Aster PDF with the same tenant, document,
content hash and `synthetic_v1` profile expect one version and one job. This is
an acceptance scenario for the future upload adapter, not an implemented queue.

## Regeneration and verification

Use the locked pypdf dependency; no new package is needed:

```sh
uv run python -m evals.build_fixture_pdfs
uv run pytest -q tests/unit/test_synthetic_fixtures.py
uv run pytest -q tests/integration/test_synthetic_pdfs.py
uv run pytest -q
```

Regeneration uses the page text in the manifest and refreshes asset hashes.
The encrypted file intentionally changes bytes due to fresh encryption
randomness. Review assets and hashes together. Change the revision/directory
when changing accepted scenarios or metric meaning; preserve the prior revision
for comparisons. Keep PDFs under 10 MiB and inspect rendered pages when changing
their content. Malformed and encrypted files deliberately cannot be read normally.

The PDF integration tests use the real local pypdf parser, without a database,
Docker, or network. Existing PostgreSQL integration tests retain their explicit
opt-in requirement (`HR_RUN_DB_TESTS=1` with dedicated role configuration).
No eval needed because this issue prepares fixture data and validates its
integrity; it changes no prompts, routing implementation, retrieval or generation.
End-to-end model, ingestion, RLS and query assertions must be added when those
features ship. Fixture expectations alone do not prove those features work.
