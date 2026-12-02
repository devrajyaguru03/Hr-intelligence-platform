# Authorized exact retrieval (DEV-91)

`PostgresPassageReader` implements the existing `PassageReader` interface. Supply
the retrieval-role connector, a `QueryEmbedder`, the current `IndexingProfile`,
and the application-role `PostgresAuditWriter`. The existing `GoogleEmbedder`
already implements query embeddings using `RETRIEVAL_QUERY`; do not embed a
question using the document task. Select the profile at the process boundary,
using the same model, dimensions and chunker revision as ingestion. No new API
endpoint, agent, schema, dependency or approximate index is introduced here.

## Behavior

1. Require a trusted scope with `documents:read`. Identity verification remains
   the responsibility of the existing authentication layer; this adapter never
   accepts an access token, client tenant field, or model-supplied identity.
2. Accept nonblank UTF-8 queries up to 2,048 bytes and integer limits from 1 to 8.
   Reject NULs, malformed Unicode, booleans and invalid limits with
   `InvalidRetrieval` before a model call or database read.
3. Embed the query before acquiring a database connection. Validate and normalize
   its vector; wrong dimensions, nonfinite values and zero vectors raise
   `IncompatibleEmbedding`. Provider failures remain `ProviderUnavailable`.
4. In one fresh, read-only scoped transaction, materialize authorized, live,
   active-version chunks with the exact configured profile. Forced row-level
   security also checks tenant and current document ACL. Exclude zero stored
   vectors, whose cosine distance is undefined.
5. Rank these candidates by pgvector cosine distance, with stable UUID/page
   tie breakers. Return up to the requested number of validated evidence items.
   Empty results, including no visible matching profile, are an empty tuple;
   old index generations are never compared in an incompatible vector space.
6. Release the read connection, then append an audit event through the separate
   application connection. Events contain a generated correlation UUID, outcome,
   duration and returned chunk IDs, never question or passage text. Audit failure
   prevents returning evidence. Read failures are mapped to safe typed errors.

`page(scope, PageRef(...))` separately rechecks current tenant, ACL, live document
and active version. It returns the first eight chunks on that page in ordinal
order. This is a bounded excerpt, not a promise of full-page coverage. It does
not call a model and can resolve an authorized active citation from an older
profile. Missing, revoked, inactive or inaccessible pages all raise the same
`InaccessibleObject` outcome. Missing capability raises `PermissionDenied`.
New HTTP routes must map these failures through the API error contract when
their slice ships; this change does not expose the adapter directly over HTTP.

## Exact baseline and fixture labels

The query ranks a materialized candidate relation. It does not order a vector
table directly, so a future approximate vector index cannot silently change
this exact baseline. pgvector documents `<=>` as cosine distance and explains
the recall/speed tradeoff of approximate indexes in its
[official documentation](https://github.com/pgvector/pgvector#querying).

`evals/datasets/retrieval_v1.json` contains nine labeled synthetic passages in
three groups and three query vectors. Each query has three expected supporting
passages. The database fixture adds closer foreign-tenant, other-principal,
revoked, deleted and unpublished vectors, plus incompatible dimensions, an old
chunker profile and a zero vector. The existing authorization fixture contributes
additional documents under a different model profile.

`evals/retrieval.py` computes recall@5 from distinct chunk IDs in actual reader
output. The denominator is the expected label set, not the number of returned
rows. `evals/test_retrieval_eval.py` replays the real PostgreSQL reader and access
assertions with a deterministic query embedder. A model judge is unnecessary for
this numeric gate; no paid model or real HR data is used.

These cases verify exact ranking and access isolation. They **do not measure
Google embedding semantic quality**, production latency, or large-corpus recall.
Before choosing HNSW, measure the real configured embedding profile on approved
synthetic policy questions and a larger labeled corpus. Compare exact versus
approximate recall under selective tenant/ACL filters and realistic concurrency.

## Reproduce

Use an approved isolated PostgreSQL 17 server with pgvector 0.8.7 and the private
role settings documented in [database authorization](database-authorization.md).
Enable `HR_RUN_MIGRATION_TESTS=1` and `HR_RUN_DB_TESTS=1` in the test process.
Never point these tests at an application database. The fixtures create and
drop randomly named test databases and use the actual non-owner runtime logins.

```sh
uv run --locked pytest -q -m 'not integration'
uv run --locked pytest -q tests/integration/test_passage_retrieval.py
uv run --locked pytest -q -c evals/pytest.ini evals/test_retrieval_eval.py
uv run --locked pytest -q
```

The complete Linux regression suite also needs the checksum-pinned tokenizer
and installed package described in [PDF extraction](pdf-extraction.md), so its
isolated Python subprocess can import the application. Provide pgvector in the
connector smoke-test database as well as in fixture-created databases.
Use `--junitxml=<private-artifact-path> -o junit_family=legacy` to record each
case's dataset revision, recall and wall time, including audit persistence.

## Verification record

Measured on 2 December 2026 using disposable PostgreSQL 17 + pgvector 0.8.7,
the local Linux/Python 3.14 test image, real scoped logins, fixed synthetic
query embeddings and the repository lockfile. The temporary database container
was removed afterward. Timings are small local samples including audit writes,
not a production performance guarantee.

| Query set | Recall@5 | Search + audit wall time |
| --- | --- | --- |
| Leave | 100% (3/3 labels) | 22.306 ms |
| Benefits | 100% (3/3 labels) | 21.014 ms |
| Remote work | 100% (3/3 labels) | 21.247 ms |

All closer forbidden vectors were excluded. Invalid vector dimensions had a
typed outcome. Revocation during query embedding was observed by the subsequent
read; stale citations were denied. Page excerpts preserved ordinal order and the
eight-item limit. SQL-injection-shaped query text did not become SQL.

| Check | Final result |
| --- | --- |
| macOS/Python 3.15: `uv run --locked --no-sync pytest -q -m 'not integration'` | 537 passed, 230 integration tests deselected; no failures/skips |
| Linux/Python 3.14: complete `tests/` plus `evals/test_retrieval_eval.py` | 770 passed; no failures/skips |
| Unit tests within the complete run | 489 passed |
| Contract tests within the complete run | 22 passed |
| Integration-marked tests within the complete run | 230 passed |
| DEV-91 real-database regression cases | 7 passed |
| DEV-91 deterministic eval cases | 3 passed |
| Standalone `-c evals/pytest.ini evals/test_retrieval_eval.py` replay | 3 passed; no paid provider calls |

The Linux container ran `python -m pytest` using its existing locked dependency
environment and the current application source installed into that disposable
container for isolated subprocesses. The host offline run used `uv`; its cache
was redirected to `/tmp` because the ordinary cache is outside the workspace
sandbox. The full run includes the unchanged `/health` test and connector,
authorization, ingestion, publication and retention regressions. There were 17
existing LangSmith/Python deprecation warnings. No linter/type checker is
configured, and none was added. `git diff --check` passed.

The standalone eval configuration also loads the installed DeepEval pytest
plugin, which emits additional upstream deprecation warnings. It does not invoke
a model judge; recall and forbidden IDs are checked in ordinary Python.

Lockfile SHA-256:
`a3c9baa56316cf9361f2355d4c8363150b2a0515281a9e3f163f1a0aa5641fd2`.

Initial full-run failures came from the temporary container setup: the isolated
parser subprocess needed an installed package, and the connector smoke-test
database needed pgvector. Both were fixed in test infrastructure, without
changing application behavior. A pytest filename collision in new tests was
also resolved before the final run.
