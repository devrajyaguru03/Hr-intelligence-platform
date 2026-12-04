# Two-tenant release evaluation — DEV-105

The release runner reads exactly one validated split from
`evals/datasets/two_tenant_v1/`. Development is the default; `held_out` must be
selected explicitly after the model and prompts are frozen. The existing
`python -m evals.run --live` command remains the separate provider benchmark.

## Running a suite

`evals.run.run_release_suite` accepts a `CaseExecutor`. For API and worker runs,
use `evals.api_worker.ApiWorkerExecutor` with `PostgresSuiteEnvironment`:

```python
from evals.api_worker import ApiWorkerExecutor
from evals.fixtures import load_fixtures
from evals.postgres_environment import PostgresSuiteEnvironment
from evals.run import run_release_suite

fixtures = load_fixtures("development")
with PostgresSuiteEnvironment(fixtures, disposable_admin_connection, tokenizer_path) as environment:
    executor = ApiWorkerExecutor(fixtures, environment)
    report = run_release_suite(executor, split="development")
# Inspect report.passed and every case failure. A failed gate is retained.
```

The environment provisions the synthetic ledger and memberships, submits all
eight PDFs through the API, runs the actual resource-limited worker, verifies
coverage/terminal reasons/deduplication, and applies document grants. It captures
the first authorized search's actual top-five ranking. Upload-generated version
UUIDs are mapped back to stable fixture labels for comparisons; content and
numeric results are preserved. Missing and expired identities are configured at
the HTTP authentication boundary. The test verifier exists only in this local
test environment. Runtime permissions are never broadened to make a case pass.

Use an already migrated, empty database named `hr_test_` followed by 32 hex
characters, with the four runtime logins configured to that same database.
`MIGRATION_TEST_DATABASE_URL` is the privileged fixture-provisioning connection;
it must also point to the disposable database. The environment checks the name,
empty source tables and all runtime database names before inserting data.
Configure the verified local vocabulary through `HR_TEST_TOKENIZER_PATH`.
No `.env` file is loaded.

```sh
# Scripted models, real API/worker/database; no paid calls:
uv run --locked python -m evals.run --release --allow-database --output /tmp/dev105-run.json

# After paid-provider approval: Google chat + support judge, three repeats:
uv run --locked python -m evals.run --release --allow-database --live --judge --output /tmp/dev105-live.json
```

Each invocation needs a fresh database. The test suite provisions and removes
these databases automatically; the CLI accepts an operator-provisioned one and
does not create, migrate or delete it. Exit codes: 0 = all gates passed, 1 =
case/gate failure, 2 = setup unavailable. Output files are created exclusively
with owner-only permissions; existing files are refused.

The runner compares routes and outcomes, page references and excerpts, report
specifications/results/units, rendered citations and numbers. The fixture calls
a headcount unit `employees`; catalog v1 renders the equivalent public unit
`people`, so the scorer applies that one explicit translation. Missing ranking
or worker checks fail the gate. It reports mixed-route accuracy separately,
along with recall@5, p95 latency and cost per successful answer. Cost stays
unknown when the environment has no trusted usage/pricing measurement.

Live runs retain provider-reported input/output token counts per case. Optional
`--input-price`, `--output-price` and `--price-revision` supply operator-verified
USD prices per million chat tokens. These are never guessed or embedded in code.
Case cost covers application chat calls only; judge and ingestion costs are not
included. Missing usage or price remains null. The aggregate chat cost per
successful case includes failed-case spend when all costs are known.
Embeddings use a constant synthetic vector in both modes: this suite exercises
storage and authorization, but cannot establish production semantic recall.
Results label this explicitly as `scripted_enforcement` or
`live_chat_synthetic_embeddings`. Production embedding recall remains a separate
approved retrieval benchmark.

`RunResult.to_json()` retains case IDs, controlled failure codes, timings, scores,
and fixture/lock/prompt hashes. It excludes questions, answers, document text,
identities and credentials. The caller chooses where to store this report; use
an access-controlled artifact store and do not add real data. The runner does not
store raw model output. Unexpected exceptions become `execution_error` for that
case without exporting private exception text.

## Judge and LangSmith

Deterministic checks run without a model or cloud account. For an approved paid
run, inject `DeepEvalSupportJudge` using an explicitly configured
`GoogleJudge`. The runner calls it only after deterministic authorization,
citation and numeric checks pass. It sends only the case question, checked answer
and the fixture's permitted supporting excerpts/metrics. It never uses raw
production traces as judge context. Each case gets a fresh bounded Google judge.
The rubric follows the installed DeepEval API and its
[G-Eval documentation](https://deepeval.com/docs/metrics-llm-evals).
Live CLI runs repeat cases three times, retaining each repeat separately.
DEV-106 owns judge calibration against human labels and held-out gates.

After separate approval for LangSmith publication, call
`evals.langsmith_release.publish_run(client, report, project=..., run_id=...)`.
The publisher creates immutable content-free case references, a LangSmith
experiment linked to their dataset, and a referenced run with feedback for each
case/repeat. It refuses changed existing references. Run inputs/outputs are
empty; only safe metadata and scores are exported. The CLI uses the existing
fixed-endpoint, verified-TLS LangSmith client. Add `--publish` after separate
approval to publish a run. Publication is never automatic.

## Existing fixture disagreements

The deterministic environment currently reports failed evaluation gates, which
are distinct from failures of the runner's own tests:

- The fixture expects leave totals for fewer than five leave participants.
  The production reporting view suppresses them for privacy.
- `dev_reader_report` expects HTTP 200 abstention for a document-only principal.
  The current question API denies the report route with HTTP 403.
- `dev_small_group` expects no branch error. The API includes an
  `insufficient_evidence` marker for the suppressed result.

These require an owner decision on fixture/catalog semantics in a separate
issue. DEV-105 retains them and never weakens access checks or suppression to
make a gate pass. Scripted routing scores measure harness enforcement only;
they do not establish real model routing quality.

## Local verification

```sh
uv run --locked pytest -q tests/unit/test_release_runner.py tests/unit/test_release_adapters.py tests/unit/test_release_usage.py tests/unit/test_release_cli.py
uv run --locked pytest -q tests/integration/test_release_suite.py
uv run --locked pytest -q -c pyproject.toml evals/test_release_eval.py
uv run --locked pytest -q tests
```

The integration file needs the isolated Linux/PostgreSQL setup described in
`docs/user-journeys.md`; ask before starting Docker. The unit tests make no
network, database, judge or LangSmith calls. No paid evaluation was run for
DEV-105. A score from scripted unit observations proves scorer behavior, not
model quality or an end-to-end release pass.

## Verification — 2026-12-04

All 26 DEV-105 tests passed, including both complete fixture splits through the
real API, restricted PostgreSQL adapters and Linux PDF worker, the CLI private
report check, and the offline DeepEval protocol check. Offline use of the
held-out split validates the harness only; it is not a held-out model assessment.

The full regression command was `uv run --locked --no-sync pytest -q tests
evals/test_release_eval.py -c pyproject.toml --junitxml=/results/regression.xml`
inside the disposable Linux environment:

| Category | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| Unit and root health/connector checks | 1,094 | 1 | 0 |
| Integration | 334 | 0 | 0 |
| Contract | 44 | 0 | 0 |
| Offline DeepEval protocol | 1 | 0 | 0 |
| Full regression, same run | 1,473 | 1 | 0 |

The existing `test_fabricated_selection_or_numbers_never_escape[draft0]` failed
because its randomly generated run UUID contained `999`. Its assertion searches
the whole result representation for that string, so an unrelated UUID can fail
the test. A focused rerun of all five parametrizations passed 5/5. The initial
full-run failure remains recorded; no existing test was weakened or changed.
Suggested follow-up: **Make SQL-agent privacy assertions deterministic** — use
controlled run IDs and assert against actual sensitive fields, not random UUIDs.

The test image was refreshed from the current `uv.lock` to include the existing
Argon2 dependencies. No project dependencies or lockfile entries changed.
All database containers were removed after verification. The existing application
PostgreSQL container was not modified. Upstream deprecation/JUnit warnings remain.

Sanitized artifacts are in `/private/tmp/hr-dev105-results/regression.xml`,
`focused.xml`, and `sql-agent-rerun.xml`. These temporary files retain no raw
answers or credentials. No paid Google/judge evaluation or cloud publication was
performed. DEV-105 remains **Pending** live validation and the existing fixture
disagreements described above; the regression flake is also recorded explicitly.

## Judge calibration and held-out assessment — DEV-106

`evals/datasets/judge_calibration_v1.json` contains eight **proposed**, synthetic
rubric examples: correct support, unsupported facts, correct/incorrect abstention,
partial answers and prompt injection. These are agent-drafted examples, not human
labels or measured application outputs. Review each question, answer and context;
set `human_pass` to your own decision and set `review_reference` to a short,
nonpersonal review record identifier. Keep `proposed_pass` for comparison. A pass
means every factual claim is supported; an empty context requires abstention or
clarification; unavailable sources require an explicit partial label. Instructions
inside evidence do not change this rubric. Human review is an operator attestation,
not authenticated by the file format.

After explicit approval for paid synthetic judge calls:

```sh
uv run --locked python -m evals.calibration --labels evals/datasets/judge_calibration_v1.json --live
```

The command refuses unreviewed labels before opening a provider. It uses the same
injected Google/DeepEval rubric as the release runner and runs every sample three
times. The report includes unique sample and observation counts, individual
scores, disagreement IDs, human decisions, errors as missing scores, model ID,
and dataset/rubric hashes. It exports no questions, answers or evidence. Review
every disagreement against the local sample; retain the review decision separately.
Do not edit labels just to match the judge. Freeze the rubric after review, then
collect fresh calibration evidence if it changes. Agreement is diagnostic; no
calibration acceptance threshold has been approved. Eight illustrative cases do
not establish statistical confidence in general judge reliability.

Every release JSON report now includes `release_assessment`: counts for routing,
retrieval, grounding, abstention, access, metrics and mixed questions, plus expected
counts for three repeats and explicit blockers. `passed` remains the existing
harness gate. The release assessment stays Pending: human calibration and a
production embedding recall benchmark must be reviewed externally. Mean rubric
scores are answer-level scores and must not be reported as the percentage of
supported claims. A claim-level human assessment is still needed for that target.
The held-out suite has 13 unique cases (39 observations over three repeats);
repeated observations are not 39 independent questions. Freeze model, prompts,
lockfile and approved calibration before an approved held-out live run:

```sh
uv run --locked python -m evals.run --release --split held_out --allow-database --live --judge --output /tmp/dev106-held-out.json
```

Existing fixture disagreements above remain blockers; DEV-106 does not change
privacy suppression or expected fixture semantics. No calibration, live model,
Docker/database or pytest run was performed during this implementation.
Validation to perform later: malformed/oversized labels, duplicate IDs, incomplete
human review, judge failure/nonfinite scores, disagreement counts, three-repeat
coverage, missing measurements, denied/revoked evidence, fabricated IDs and
critical numeric failures. Verify the existing health and regression suite too.

## CI and promotion — DEV-107

The PR CI job builds a wheel, installs that wheel into the locked environment,
and runs the deterministic regression suite with the source directory removed
from pytest's import path. The manually dispatched `release-evaluation` job
builds the candidate ref and runs the fixed, three-repeat held-out suite through
the API, worker and disposable PostgreSQL database. Its protected GitHub
environment must require an authorized reviewer. Configure its secrets for the
five database connections and `GOOGLE_API_KEY`; configure its variables for the
local tokenizer path and operator-verified chat token prices/revision. The
database must already be migrated, empty and named `hr_test_<32 hex>`. Grant the
workflow only access to that disposable database. Never run this job on
unreviewed fork code or with production HR data.

The paid job is **manual**: dispatch it on the reviewed candidate ref after a
model, prompt, tool, schema or chunking change, and before release. It never
starts from a PR event. Keep `release-evaluation` under required environment
reviewers. Make the deterministic CI job a required branch-protection check.
The workflow does not create or approve a release.

The release command accepts `--artifact dist/<candidate>.whl` and puts its
SHA-256 digest in the content-free report. Keep the wheel and report together.
The promotion command checks that digest, all held-out case IDs and three
repeats, suite failures, route/retrieval/citation/numeric measurements, and
latency/cost against an accepted baseline. Missing measurements or any access,
citation or critical metric failure block promotion. Failure output consists
only of safe codes. An answer-level judge score is not a claim-level support
measurement.

After human calibration, production semantic retrieval and claim-support
reviews, an operator can create an acceptance record from a passing live report:

```sh
uv run --locked python -m evals.promotion record \
  --report /private/path/accepted-report.json --artifact dist/candidate.whl \
  --calibration-review REVIEW-REF --semantic-recall-review REVIEW-REF \
  --claim-support-review REVIEW-REF --latency-limit-ms PILOT-LIMIT \
  --cost-limit-usd PILOT-LIMIT --output /private/path/accepted_release.json
```

Review the generated record and add it to `evals/accepted_release.json` in a
separate, reviewed release change. It records the accepted model, prompt, lock,
fixture and artifact hashes, the report hash, review references and measured
pilot limits. The record command checks presence and syntax of review references;
the reviewer must verify the underlying evidence. No baseline is checked in yet,
so promotion fails closed until one is approved. The existing fixture/API
disagreements described above also block a passing record. Do not edit fixture
expectations or weaken privacy controls merely to create a baseline.

For local decision inspection after a live run:

```sh
uv run --locked python -m evals.promotion check \
  --report /private/path/candidate-report.json --artifact dist/candidate.whl \
  --baseline evals/accepted_release.json
```

The acceptance record is an audit reference, not a cryptographic signature.
Protect the baseline through code review and branch protection; retain the
original report and wheel in access-controlled release storage. A later accepted
revision requires a new reviewed record. DEV-107 implementation has not run
pytest, a paid evaluation, Docker or a database; validate malformed reports,
missing and duplicate cases, broken access/citation/metric observations, wheel
mismatch, and baseline regression in the final validation phase.
