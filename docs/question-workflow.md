# Question orchestration (DEV-99)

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

Final synthesis, combined evidence verification and the HTTP question route remain
separate work. Do not expose this intermediate execution as a verified answer.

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
