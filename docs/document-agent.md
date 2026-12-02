# Bounded Document Deep Agent — DEV-93 / DEV-94

`DocumentAgent` uses `create_deep_agent` from **deepagents 0.7.44**. Its compiled
runtime is a LangGraph graph. Each `run` constructs a new graph with private
in-memory state, an injected tool-capable model and an injected `PassageReader`.
It has no persistent checkpointer, shared scratch store, production filesystem
backend, shell backend, skills, or subagents.

## Behavior and integration

The model sees exactly `search_passages(query, k)` and
`get_page(document_version_id, page)`. The effective tool list is checked after
middleware assembly and again when the model binds tools. A separate execution
guard rejects forged tool names. A private harness profile disables default
delegation and excludes filesystem, execution and todo tools. Summarization is
disabled to avoid hidden, unbudgeted model calls. The SDK's filesystem scaffolding
can remain registered internally, but every unapproved operation is rejected
before execution, even if a model fabricates its name.

The trusted scope comes from the authentication layer, outside model arguments.
Page lookup resolves a document ID only from versions discovered in this run.
Both tools delegate to the existing authorized, audited passage reader; page
reads also use `CitationService`. Every read rechecks active version and current
access. Known revocation during a follow-up page read clears earlier evidence
and stops the branch.

Limits are four attempted tool calls total, including one invalid-argument
correction; eight distinct passages across the run; at most six model turns;
and a 30-second deadline covering graph execution and optional observation.
An oversized parallel tool batch is rejected before dispatch. Tool operations
are serialized within a run. Provider requests receive the remaining timeout
and a bounded retry setting. Inaccessible, provider, invalid-tool, exhausted-budget
and timeout outcomes never include raw exceptions. Failure results discard
evidence and candidate text.

```python
from functools import partial
from uuid import uuid4

from hr_intelligence_platform.backend.adapters.document_telemetry import export_document_trace
from hr_intelligence_platform.backend.adapters.model_resources import open_document_model
from hr_intelligence_platform.backend.agents.document import DocumentAgent

# Entry-point composition: config, environment, reader and verified_scope are injected.
async with open_document_model(config, environment) as model:
    agent = DocumentAgent(
        model, reader,
        observer=partial(export_document_trace, environment=environment),
    )
    result = await agent.run(verified_scope, question, run_id=uuid4())
```

The model's final response is bounded JSON: `{"abstain": false, "claims":
[{"chunk_id": "...", "quote": "Complete source statement."}]}`. Extra fields,
duplicate JSON keys, malformed types, empty claims and explicit abstention
produce `insufficient_evidence`. No raw model prose is returned as an answer.

`application/document_verification.py` checks every claim against the private
run's evidence. Only exact complete statements (split on sentence-ending
punctuation followed by whitespace) survive; surrounding whitespace is ignored.
Substring matches and paraphrases are rejected. Unknown chunk IDs and unsupported
claims are omitted. If nothing survives, the response is exactly
`Cannot answer from authorized documents.` with no evidence. Duplicate supported
claims are collapsed. Oversized rendered answers abstain rather than truncate.

Conflicting chunk identities, multiple versions of one document, or a version
assigned to different documents fail closed. Citations and page/version identity
come from tool results, never model-supplied coordinates. After drafting, each
selected page is reread through `CitationService` and the authorized, audited
`PassageReader`. The original chunk must still be present with identical content
and coordinates. Revocation/replacement produces abstention; provider failures
remain unavailable. These bounded rereads stay inside the 30-second deadline,
with no model call or held database transaction. They are application checks,
not additional model tool calls. At most eight distinct pages are checked.

`DocumentAgentResult.status == "candidate"` now means an extractive document
branch whose source provenance has passed these checks. It remains a branch
result, not a complete `QuestionOutcome`. The question HTTP endpoint, SQL agent,
routing and synthesis across agents remain future slices.

**Limits:** provenance is not semantic truth or relevance. A hostile PDF may
contain false policy statements or instructions; this code does not prove them
true or detect every instruction. It prevents their text from granting tools or
changing scope and does not execute it. Quotes must be treated as untrusted text
by future consumers and rendered safely by the UI. Sentence splitting is deliberately
conservative: abbreviations, lists and cross-sentence context can cause abstention
or require human review. Arbitrary paraphrase verification and real-model relevance
remain release evaluation work. Access is current at the final checked read; a
citation opening must still reauthorize, as the existing page route already does.

Cancellation stops model execution and prevents subsequent reads or late results
from being accepted. The existing synchronous passage port runs in a worker
thread. Cancelling an await cannot kill an already executing thread: its
database statement/provider timeout still bounds that operation. It cannot
publish late evidence or trigger another tool call. Optional export may likewise
finish in its bounded I/O thread after the caller stops waiting.

## LangSmith observability and golden data

Automatic framework tracing is disabled around the agent, even when tracing is
enabled globally. Raw framework traces include questions, PDF text and tool
arguments. `document_telemetry.py` reconstructs metadata-only root, model and
tool spans: run ID, timings, outcome, call/evidence counts and prompt revision.
It does not export tenant/principal IDs, question text, answers, excerpts, tool
arguments, exception details, runtime environment or credentials. Export errors
do not fail the request. The existing PostgreSQL reader retains its mandatory
append-only access audit.

The versioned golden dataset is
[`evals/datasets/document_agent_v2.json`](../evals/datasets/document_agent_v2.json).
All 13 cases and the policy fixture are synthetic. They cover policy lookup,
page lookup, empty evidence, cross-tenant access, mid-run revocation, PDF prompt
injection, outage, loops, deadlines, forged shell calls, invalid-argument
correction, a mixed question's document branch and unsupported usage metrics.
Development and held-out labels are preserved in LangSmith dataset splits.
Routing/clarification and mixed-branch outage synthesis require the later
question graph and are not evaluated as implemented features here.

Local golden export needs no credentials. Before an approved live run, configure
`LANGSMITH_API_KEY` through the process environment or a secret manager; never
paste keys into chat or commit them. Set `LANGSMITH_WORKSPACE_ID` if required.
No command below reads a `.env` file.

```sh
uv run --locked python -m evals.langsmith_document_agent
```

This command only writes
[`evals/datasets/document_agent_v2.langsmith.jsonl`](../evals/datasets/document_agent_v2.langsmith.jsonl)
locally. It does not connect to LangSmith or upload anything. Manually create
**hr-document-agent-golden-v2** in LangSmith and import that JSONL, preserving
its `inputs`, `outputs` and `metadata` objects. The previous v1 file remains unchanged.
`metadata.case_id` identifies each case independently of cloud-assigned UUIDs.
Missing, duplicate, additional or changed examples fail validation before paid calls.
Live evaluation validates the uploaded references read-only and uses the actual
cloud example UUIDs for trace links. No automatic dataset upload is part of the runner.

## DeepEval agent evaluations

DeepEval remains the existing **development** dependency, version 4.3.6 in the
lockfile. It scores actual `DocumentAgent.run` outputs and ordered attempted
tool calls using `LLMTestCase`, `ToolCall`, `EvaluationDataset` and `assert_test`:

- `ToolCorrectnessMetric` checks tool selection against the goldens. Offline
  enforcement cases require an exact ordered trajectory and use a model stub
  that raises if a paid judge is invoked.
- Live cases use real Gemini function calling with synthetic retrieval.
  `ArgumentCorrectnessMetric` checks argument quality and `GEval` scores supported
  claims, completeness, citation use and abstention at a 0.95 threshold. Each
  metric receives the bounded Google judge explicitly, never default OpenAI.
- Python checks exact status, permitted evidence, four-call/eight-passage limits,
  zero fabricated citation IDs and allowed numeric facts. Mixed questions are
  labeled separately and must not invent SQL usage totals.

This uses DeepEval's end-to-end/tool-call evaluation approach. DeepEval tracing
and its trace-dependent `TaskCompletionMetric` are not enabled: LangSmith owns
observability. The outcome rubric is evaluated by `GEval` instead. Do not
configure a Confident AI upload key for this workflow. Disable DeepEval telemetry,
automatic dotenv loading and legacy key-file loading in the evaluation process:

```sh
DEEPEVAL_DISABLE_DOTENV=1 DEEPEVAL_DISABLE_LEGACY_KEYFILE=1 \
DEEPEVAL_TELEMETRY_OPT_OUT=YES \
uv run --locked deepeval test run evals/test_document_agent_eval.py
```

That runs 13 deterministic cases; nine paid cases, repeated three times each,
remain skipped without opt-in (27 live runs).
Scripted trajectories demonstrate enforcement, not real-model prompt-injection
robustness or answer quality. Paid results must be reported separately.

After approval, configure `GOOGLE_API_KEY` and LangSmith access privately,
manually upload the goldens, then run:

```sh
HR_RUN_AGENT_EVALS=1 DEEPEVAL_DISABLE_DOTENV=1 \
DEEPEVAL_DISABLE_LEGACY_KEYFILE=1 DEEPEVAL_TELEMETRY_OPT_OUT=YES \
uv run --locked deepeval test run evals/test_document_agent_eval.py
```

The paid suite verifies the manually uploaded cloud dataset, then reuses the
single project named by `LANGSMITH_PROJECT` (default `hr-document-agent`). It
creates that tracing project only if missing and never changes an existing
project's configuration. Each evaluation invocation gets a fresh UUID in trace
metadata as `evaluation_run_id`; all cases and repeats from that invocation
share it. Filter by that field to compare evaluation runs within one project.
Model/prompt/package versions and lockfile hash are recorded in the
`evaluation_configuration` feedback on each trace. Native LangSmith experiments
are separate project/session objects; these are grouped tracing runs with
feedback, not separate native experiment comparison columns. Each sanitized run
links to its manually uploaded golden example. Numeric DeepEval metric scores and the deterministic
safety gate are saved as LangSmith feedback. Judge explanations are not exported.
Missing access, golden drift or evaluation errors fail the live run; they do
not count as passing. Local export failures produce a safe message.

## Tests and limits

```sh
uv run --locked pytest tests/unit/test_document_agent.py \
  tests/unit/test_document_agent_telemetry.py \
  tests/unit/test_document_model_resources.py \
  tests/contract/test_document_agent_wire.py -q
uv run --locked pytest tests/integration/test_document_deep_agent.py -q
uv run --locked pytest -q
```

Integration tests use the existing isolated-database fixtures and restricted
logins. They require the documented private database environment configuration
and approval before starting Docker. The Gemini wire-contract test uses mocked
HTTP, so it sends no network traffic and requires no real provider key.

Known release limits: live evaluations require valid privately configured
credentials and the manual golden upload; the question API remains a later
issue. Existing Linux-only parser regressions require the approved Linux test
environment. No lint/type-check tools are configured in this repository.

References: [Deep Agents customization](https://docs.langchain.com/oss/python/deepagents/customization),
[harness profiles](https://docs.langchain.com/oss/python/deepagents/profiles),
[DeepEval agent evaluation](https://deepeval.com/guides/guides-ai-agent-evaluation),
[tool correctness](https://deepeval.com/docs/metrics-tool-correctness),
[argument correctness](https://deepeval.com/docs/metrics-argument-correctness),
[LangSmith datasets](https://docs.langchain.com/langsmith/manage-datasets-programmatically).

## DEV-94 deterministic verification evaluations

`evals/datasets/document_verification_v1.json` contains nine synthetic cases for
fabricated citations, unsupported numbers, removed negation, missing evidence,
conflicting versions, hostile PDF instructions and unsupported metrics. The
DeepEval test calls the real verifier, builds `LLMTestCase` / `EvaluationDataset`
from its result, and scores exact expected output with a local `BaseMetric`.
No judge or cloud service is used. This follows the
[DeepEval custom metric contract](https://deepeval.com/docs/metrics-custom).

```sh
DEEPEVAL_DISABLE_DOTENV=1 DEEPEVAL_DISABLE_LEGACY_KEYFILE=1 \
DEEPEVAL_TELEMETRY_OPT_OUT=YES \
uv run --locked --no-sync deepeval test run evals/test_document_verification_eval.py
uv run --locked --no-sync pytest tests/unit/test_document_verification.py -q
```

The 13 existing offline agent trajectories also use structured final output.
Synthetic hostile text is consistent between search and final page rereads.
The v2 golden references expect quotations rather than unrestricted prose.
These checks prove deterministic enforcement; paid Gemini/judge evaluations
remain separately approved work after manual dataset upload. No dependency was added.
