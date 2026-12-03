# Question orchestration and verified answers (DEV-99 / DEV-100)

`open_question_service` now yields `CitedQuestionService`, whose `ask` method
returns a final `QuestionOutcome`. The original evidence-only `QuestionService`
and `LangGraphQuestionWorkflow` remain available for execution tests and evals.
DEV-100 does not register the HTTP route; endpoint composition remains separate.

## Verified answers (DEV-100)

The final service composes the existing graph with an `AnswerSynthesizer`,
`PassageReader` and `ReportReader`, all injected at the composition root.
Application code imports no database, HTTP or agent framework libraries.

1. Validate the trusted scope, question and run identity. The graph keeps its
   existing audited capability checks and independently scoped agent tools.
2. Reserve up to five seconds from the shared 30-second budget for finalization.
   Refresh evidence through scoped, audited reader ports before sending it to the
   synthesis model: a fast branch may have waited for a slower sibling.
3. Make at most one tool-free, native asynchronous synthesis call. Its JSON contains
   only complete document quotations and report selections with exact report
   specification, unit and numeric row. No model-written answer prose is accepted.
   Bound input to 128 KiB and output to 32 KiB; disable raw LangChain/LangSmith traces.
   Allow at most eight document claims and sixteen report rows.
4. Check quotations with the existing complete-statement document verifier.
   Check report index, row index, metric, dimensions, filters, period, unit,
   grouping and Decimal result against the current run's evidence. Remove
   unsupported selections. Duplicate JSON keys, extra fields, malformed outputs
   and explicit abstention fail closed. No judge decides citation/numeric validity.
5. Recheck evidence after synthesis through the same scoped reader ports. Require
   exact document/version/page/chunk content and unchanged report inputs, units
   and rows. Preserve the latest report observation time. A changed/revoked source
   removes that source; a valid sibling may still answer. Rechecks are per source,
   concurrent and request-local, with no shared result cache.
6. Render checked quotations with PDF version/page references, and checked report
   rows with period, grouping, filters, units and observation time. Quote untrusted
   grouping/filter/unit strings so embedded control characters cannot masquerade
   as output labels. Deduplicate claims. Never truncate a claim to fit the final
   8192-character answer limit; abstain instead.

`complete` requires supported claims from every requested source. `partial` starts
with **Partial answer** and identifies the missing source with a bounded reason.
No supported claims yields `insufficient_evidence`; ambiguous requests return
`clarification` without synthesis. A synthesis failure or timeout abstains rather
than publishing an unverified answer. Caller cancellation drains synchronous
reader operations and cancels native model I/O. As in DEV-99, cleanup can extend
wall-clock response time beyond the useful-work deadline.

Source adapters remain responsible for tenant, principal, active-version and ACL
enforcement and append-only data-access audits. Every HTTP entry must authenticate
and resolve fresh membership before creating the trusted scope; never accept it
from client or model fields. The previously documented document-membership policy
gap during an already-running request remains a separate database-policy issue.
DEV-100 adds no grants, schema changes, dependencies, SQL execution or agent tools.
Verification proves source provenance and numeric fidelity, not the truth of a
source statement or the relevance/completeness of model-selected evidence.

## Answer evals and Groq judge

`evals/datasets/question_answers_v1.json` contains 14 synthetic cases covering
single-source and mixed answers, clarification, outage, unsupported metrics,
revoked access, cross-tenant access, forged citations, incorrect numbers/units/
periods, hostile output and abstention. The offline DeepEval suite calls the real
application service and graph with scripted model responses and scoped fake
readers. Its strict Python metric measures enforcement, not live model quality.
Report mixed cases separately and require zero citation, access or numeric errors.

The owner selected Groq for the LLM judge. The opt-in live suite keeps actual
answer synthesis on Google and uses Groq `openai/gpt-oss-120b` for GEval, with a
0.95 support/coverage threshold, in addition to exact Python checks. Eight live
scenarios run three times each; judge requests are capped at two per case, with
one transport attempt per call. The judge adapter translates DeepEval's flat
score schema into Groq strict JSON schema and validates 0–10 scores. It uses the
existing HTTPX Groq transport, a fixed HTTPS endpoint and no production fallback
changes. See [Groq structured outputs](https://console.groq.com/docs/structured-outputs)
and [DeepEval custom metrics](https://deepeval.com/docs/metrics-custom).

Run deterministic checks with the locked environment:

```sh
uv run --locked --no-sync pytest -q tests/unit
uv run --locked --no-sync pytest -q tests/integration/test_cited_answers_database.py
uv run --locked --no-sync pytest -q -m integration
uv run --locked --no-sync pytest -q
DEEPEVAL_DISABLE_DOTENV=1 DEEPEVAL_DISABLE_LEGACY_KEYFILE=1 DEEPEVAL_TELEMETRY_OPT_OUT=YES uv run --locked --no-sync deepeval test run evals/test_question_answer_eval.py -k offline
```

Database tests require an approved disposable PostgreSQL server with the existing
role configuration. Existing parser tests also need Linux and the checksum-pinned
tokenizer described in `pdf-extraction.md`.

Only after paid-run approval, make `GOOGLE_API_KEY` and `GROQ_API_KEY` available
privately in the process environment, leave Confident AI upload credentials unset,
and run the same DeepEval command with `HR_RUN_QUESTION_ANSWER_EVALS=1` and `-k live`.
The runner disables automatic secret-file loading and does not read `.env`.
No real HR data may be used. Record live results separately from offline scores.

## Original evidence execution (DEV-99)

`QuestionService.ask` coordinates typed document, SQL, mixed and clarification
routes. It returns `QuestionExecution`: evidence and source execution status for
the next synthesis/verification stage. `complete` means each requested source
returned evidence; it does not certify a final natural-language answer.
This issue does not register `POST /v1/questions` or publish unverified model prose.

## Execution and composition

The caller first validates the OIDC token and resolves fresh membership through
the existing `AuthenticationService`. Only its `TrustedScope` may enter this
service. Do not construct scope from a question body, model response or client IDs.
`QuestionCommand` validates nonblank, NUL-free text under 8192 UTF-8 bytes and
allows only auto/document/sql/both modes. Public `QuestionRequest` shares these
rules and continues to reject identity fields.

At the API/worker boundary, `open_question_service(config, environment,
passages=..., reports=..., audit=...)` injects existing scoped reader ports and a
mandatory `SecurityAudit`. Its async context owns the Google model's synchronous
and asynchronous clients. It uses the existing Deep Agents, with their private
scratch spaces, four-call budgets, eight-passage/four-report result limits and
tool allowlists. There is no new dependency or database migration.

The graph is built per request and carries run ID, question, route, independent
branch results and merged execution. Scope, pools, models and credentials remain
in injected collaborators outside state. There is no persistent checkpoint.

1. Audit source capability checks; deny unavailable explicit modes before model use.
2. Ask the native async routing model for schema-validated route and ambiguity.
   Dates without an explicit reference, unclear entities and unclear metrics
   require clarification. Even explicit source modes pass through this ambiguity
   check. A clear explicit mode overrides source classification, not clarification.
3. Check and audit the selected route against verified capabilities. A mixed
   request requires both permissions; it is never silently downgraded.
4. Start selected branches concurrently under the same scope and run ID. Each
   child owns a separate result; neither writes shared evidence collections.
5. Validate result types, run IDs and bounded evidence; merge passages by chunk ID
   and reports by report specification. Conflicting duplicate results fail closed.
6. Return complete evidence, labeled partial execution, clarification, or
   insufficient evidence with allowlisted branch reasons. A SQL clarification
   discards all branch evidence and requests clarification for the whole question.

Routing, authorization and agent work share one monotonic deadline, initially
30 seconds. Routing failure raises safe `ProviderUnavailable`; it never guesses
a branch. Completed evidence survives a sibling timeout. After the cutoff, no new
agent work starts and late results are discarded.

## Cancellation and resource ownership

Native async model calls are cancelled directly. The existing database adapters
are synchronous and run in threads. Cancelling an asyncio await cannot kill such
a thread. `run_blocking` therefore shields each operation, waits for its context
managers to release the transaction/pool checkout, and then propagates cancellation.
The coordinator cancels and drains both children, including repeated caller
cancellation. Provider cleanup errors cannot replace cancellation or expose data.

The 30-second deadline stops useful work, but response unwinding may take longer
while bounded synchronous I/O releases resources. Database statements retain their
five-second timeout; pool acquisition and other bounded operations can add cleanup
time. This is not a guaranteed 30-second wall-clock HTTP response. A future hard
response-time requirement needs a reviewed asynchronous database cancellation design.

Framework tracing is disabled around the graph and router. No raw question,
document text, filters, model output, credentials or provider exception is logged.
Authorization decisions use the existing append-only security event port; source
reads retain their existing scoped data audits. Audit failure fails the request closed.

## Validation

Use the locked environment. `--no-sync` reuses it without downloading or adding dependencies.

```bash
uv run --locked --no-sync pytest -q tests/unit
uv run --locked --no-sync pytest -q tests/contract/test_question_agents.py
uv run --locked --no-sync pytest -q tests/integration/test_question_workflow_database.py
uv run --locked --no-sync pytest -q -m integration
uv run --locked --no-sync pytest -q
DEEPEVAL_DISABLE_DOTENV=1 DEEPEVAL_DISABLE_LEGACY_KEYFILE=1 DEEPEVAL_TELEMETRY_OPT_OUT=YES uv run --locked --no-sync deepeval test run evals/test_question_routing_eval.py -k offline
```

Database tests need owner approval and a disposable PostgreSQL 17 + pgvector server,
as described in `database-authorization.md`. Linux-only parser regression tests
must run in the approved Linux environment with the pinned tokenizer. Unit,
contract and integration tests use synthetic data and controlled model outputs.
Existing authentication tests cover missing/expired tokens; new real-agent tests
cover wrong tenant/principal and document revocation. A real query timeout proves
cancellation returns a checked-out connection before unwinding.

The 12-case DeepEval dataset exercises all routes, ambiguous dates/entities/metrics,
unsupported metrics, partial outages, revoked documents and cross-tenant failures.
Offline decisions are scripted: their score measures workflow enforcement, **not**
real routing accuracy. Evidence identity, numeric results and units are checked in
Python, with no paid judge. The live suite calls Google for routing and repeats
each case three times. Report mixed cases separately; require at least 95% routing
accuracy and zero access/evidence/numeric failures (the initial per-case gate here
is stricter and requires every case to pass). This suite does not measure final
answer faithfulness or retrieval recall, which belong to their existing suites.

Paid execution requires separate explicit approval, privately configured model
credentials, no Confident AI upload credentials, and `HR_RUN_QUESTION_ROUTING_EVALS=1`.
After approval, run the same DeepEval command with `-k live`. The implementation
does not read `.env` or enable live calls by default.

## Known boundaries and follow-up

Final synthesis and combined verification are provided by DEV-100 above. The HTTP
question route remains separate work. Do not expose intermediate execution as a
verified answer.

Existing reporting RLS rechecks current membership on every read. Existing document
reads recheck ACL/version visibility but rely on fresh authentication for membership
revocation. Recheck authentication before each request; never cache a scope between
questions. Suggested follow-up: **Recheck document membership on every read**,
covering membership revoked during an already-running question. That requires
reviewed database policy work and is outside DEV-99; no policy was weakened here.

## Verification evidence — 2026-12-03

Implementation and deterministic validation are finished. DEV-99 remains **Pending**
because live Google routing quality has not been measured. The owner approved
isolated PostgreSQL tests and did not approve paid model evals. No live model calls
were made and no live routing accuracy is claimed.

| Check | Passed | Failed | Skipped / excluded |
| --- | --- | --- | --- |
| Unit suite | 788 | 0 | 0 |
| DEV-99 database cases | 6 | 0 | 0 |
| Host integration suite | 283 | 0 | 20 Linux-only |
| Full host regression, including `/health` | 1125 | 0 | 20 Linux-only |
| All 20 Linux-only cases, rerun in Linux | 20 | 0 | 0 |
| Offline DeepEval workflow enforcement | 12 | 0 | 36 paid live repetitions excluded |

The regression suite contains the unit, contract and integration cases; these
counts must not be added as independent totals. All 1145 collected regression
cases passed across the two platforms, with no outstanding skipped regression
case. Offline mixed-source enforcement passed 4/4 labeled cases. This is scripted
enforcement evidence, not a live model quality result.

Database checks used a fresh PostgreSQL 17 + pgvector container, generated private
credentials, actual least-privilege runtime logins and synthetic fixtures. The
Linux tests used the existing local test image and checksum-verified Gemma asset;
the database pipeline shared PostgreSQL's loopback network namespace, preserving
the TLS policy. Temporary containers/networks and staging copies were removed.
The owner's database and `.env` were not used. Earlier test harness setup failures
were corrected without changing application security policy.

`git diff --check` passed. No dependencies, schema, commits, pushes or branches
were created. No linter/type checker is configured, and none was added. Existing
upstream LangSmith deprecation warnings remain. The installed versions checked
were LangGraph 1.2.24, LangChain Core 1.8.5 and DeepEval 4.3.6; implementation was
checked against the [StateGraph API](https://reference.langchain.com/python/langgraph/graph/state/StateGraph)
and [DeepEval custom metric documentation](https://deepeval.com/docs/metrics-custom).

## DEV-100 verification evidence — 2026-12-03

Implementation and deterministic validation are finished. Assessment: **Pending**,
awaiting live synthesis/quality results. The owner approved Google generation
with a Groq `openai/gpt-oss-120b` judge. Neither API key was available to the
execution process at verification time; `.env` was not read and no paid request
was made. The 0.95 live support/coverage threshold has not been measured.

| Check | Passed | Failed | Skipped / excluded |
| --- | --- | --- | --- |
| Final unit suite | 881 | 0 | 0 |
| DEV-100 database cases | 8 | 0 | 0 |
| Host integration suite | 291 | 0 | 20 Linux-only |
| Full host regression, including health | 1225 | 0 | 20 Linux-only |
| All Linux-only cases, rerun in Linux | 20 | 0 | 0 |
| Additional Groq/GEval wiring test after full collection | 1 | 0 | 0 |
| Offline DeepEval answer enforcement | 14 | 0 | 24 paid live repetitions excluded |

These suites overlap and their counts must not be added. The final unit suite
includes the additional Groq/GEval wiring test. All 1246 regression cases were
covered across the host run, Linux run and that additional focused test, with
no outstanding skipped deterministic case. Offline mixed-source enforcement
passed 10/10 cases; this is not a live model quality score.

Database checks used generated private credentials, actual restricted runtime
logins and synthetic fixtures in disposable PostgreSQL 17 + pgvector containers.
Linux parser checks used the existing installed image, staged project source
available to isolated Python subprocesses, and the checksum-verified Gemma asset.
The Linux database pipeline used PostgreSQL's loopback network namespace without
weakening TLS rules. Temporary containers, staged files and generated credentials
were removed. Test-harness fixture/collection/import setup failures were corrected
and the required tests then passed; application security controls were unchanged.

`git diff --check` and compilation checks passed. No dependency, schema, branch,
commit, push or PR was created. No linter or type checker is configured; none was
added. Existing upstream LangSmith/DeepEval Python deprecation warnings remain.
The installed versions checked were DeepEval 4.3.6 and LangChain Core 1.8.5.
