# DEV-79 model configuration and benchmark

The model adapters are available when the API or worker starts with
`HR_MODELS_ENABLED=1`. The current API remains a health endpoint.
Question handling, evidence verification and the ingestion workflow ship in
later slices. Starting an enabled process validates settings and constructs
clients locally. The benchmark verifies live model access separately.

| Setting | Candidate default or accepted values |
| --- | --- |
| `HR_GOOGLE_CHAT_MODEL` | `gemini-3.8-flash` with `low` thinking |
| `GOOGLE_API_KEY` | Required process secret when models are enabled |
| `HR_GROQ_CHAT_MODEL` | Unset by default. Set to `openai/gpt-oss-20b` or `openai/gpt-oss-120b` to enable chat failover. |
| `GROQ_API_KEY` | Required process secret when Groq chat is enabled |
| Google embedding model | `gemini-embedding-001` |
| `HR_EMBEDDING_DIMENSIONS` | 768 (default) or 1536. A change requires a separate index profile and reindexing. |
| Prompt revision | `hr-answer-v2` |
| Tokenizer | Provider-managed for chat and embeddings. The adapters enforce input byte limits locally. The PDF ingestion chunker must honor the byte cap as well as its token target. |
| Processing region | Google Gemini Developer API and GroqCloud public endpoints. This configuration does not select or verify a processing region. |
| Chat call limits | Up to two attempts, six seconds of transport timeout per attempt by default, and up to 1,024 output tokens per attempt. |
| Embedding call limits | Up to two attempts and up to 16 inputs per batch, with a 2 KiB limit per input and 8 KiB combined. |

Set secrets through the process environment or a secret manager. Remove any
older `HR_GOOGLE_CHAT_MODEL` override or set it to `gemini-3.8-flash`. Review both
providers' data handling and processing regions before enabling them for real HR
inputs. Groq failover is opt-in. It uses the second attempt only when Google
returns a structured daily quota violation and the operation still has time.
Short or ambiguous quota failures surface as provider unavailable. Timeouts and
selected upstream server errors permit a retry within the same attempt budget.
If Groq also fails, the existing API error mapping returns a generic 503.
Embedding quota exhaustion returns the same typed failure. Ingestion can retry
later through its job policy. Retrieval must use Google vectors from the active
index profile.

Google chat sends a 30-second server deadline to meet the provider minimum
while retaining its six-second local transport timeout by default. The synchronous
adapter checks an elapsed-time budget before retries and rejects late results.
The question workflow must enforce its own end-to-end deadline when it ships.

## LangSmith tracing POC

Run the POC before the live benchmark. It runs the real adapters against
simulated provider responses, including a Google daily quota error followed by
a successful Groq attempt. It does not contact Google or Groq.

```bash
uv run --locked python -m hr_intelligence_platform.backend.model_poc
```

To view the trace in LangSmith, enter your LangSmith key in the existing local
`.env` using the variable names in `.env.example`. Set `LANGSMITH_PROJECT` to a
dedicated project name or use the default `hr-intelligence-poc`. Add your own
Google and Groq keys to the same local file for later live model use. The tracing
POC itself only requires the LangSmith key when exporting.

```bash
uv run --locked --env-file .env python -m hr_intelligence_platform.backend.model_poc --export
```

Open the project in LangSmith and find the `synthetic-model-poc` trace by the run
ID printed in your terminal. Expand `route` to see Google report daily quota
exhaustion and Groq complete the request. The document and query embeddings and
synthesis appear alongside it. The trace carries timestamps, provider IDs and
outcomes. Model inputs, outputs, embeddings and raw errors stay local. The POC
does not enable global automatic tracing. Running it without `--export` keeps the
entire demonstration offline.

## Synthetic benchmark

On 2026-12-01 the final regression suite passed all 98 tests, including the
four PostgreSQL role checks against the dedicated local test database. The
simulated POC also successfully exported trace
`06cf29b5-d249-4cbe-8255-5742cafd7377` to LangSmith. Its provider responses
were synthetic.

The 2026-12-01 live comparison supports retaining **768 dimensions** for
`gemini-embedding-001`. Both tested sizes had recall@5 and mean reciprocal
rank of 1.0. Each expected passage ranked first across all six questions.
768 uses half the vector dimensions of 1536.

Gemini 3.8 Flash is the sole configured Google chat model. It uses `low`
thinking because 3.8 rejects `minimal`.
[Google model reference](https://aistudio.google.com/docs/models/gemini-3.8-flash)

The 3.8 benchmark stopped on a Google HTTP 503. Groq routed all 8 cases
correctly and passed all 7 numeric checks. It missed required citations in
the policy, report and mixed cases. Both embedding sizes again ranked the
correct passage first in all six cases. All 98 regression tests passed after
the switch, including PostgreSQL. The chat configuration remains unqualified.
The 3.8 DeepEval rerun completed with 0 of 14 cases passing. All cases failed
before scoring due to Google HTTP 503, Google HTTP 429, or read timeouts.
Groq's answer checks also rely on the Google judge.

| Chat candidate | Live evidence |
| --- | --- |
| `gemini-3.5-flash-lite` | Returned valid answers after the deadline fix. The single-attempt benchmark stopped on an HTTP 503, so there is no complete routing score. |
| `openai/gpt-oss-20b` | Routed all 8 cases correctly. The policy and report cases omitted required citations in the rerun. |

In the earlier Gemini 3.5 run, DeepEval passed **3 of 14** cases. Groq's report case scored 0.60, below the
0.95 cutoff. The remaining failures did not yield a score in the captured
run. Neither chat candidate is qualified for the pilot. The benchmark
scorer now allows dates supplied by the question or report so they do not
count as extra HR figures. This change does not resolve missing citations.
The public model IDs and capabilities are documented by
[Google](https://ai.google.dev/gemini-api/docs/models) and
[Groq](https://console.groq.com/docs/structured-outputs).

The benchmark uses the versioned Northstar dataset in `evals/datasets/`.
It compares Gemini and Groq chat for routing, citation and numeric checks, and
compares 768- and 1536-dimensional Google embeddings for recall@5 and mean
reciprocal rank. The separate DeepEval check scores answer support, completeness
and abstention. Cases with withheld evidence test adapter abstention; tenant
authorization and partial outage handling belong to later workflow tests.

After approval, use dedicated development API credentials in the process
environment and run the synthetic checks from the repository root:

```bash
uv run --locked python -m evals.run --live
DEEPEVAL_DISABLE_DOTENV=1 DEEPEVAL_TELEMETRY_OPT_OUT=1 CONFIDENT_TRACING_ENABLED=NO \
  HR_RUN_MODEL_EVALS=1 uv run --locked deepeval test run evals/test_model_eval.py
```

The comparison requests at most 38 provider calls. The separate DeepEval check
requests at most 36 calls, including the Gemini judge. This dataset is an
adapter benchmark. Use the larger release dataset and gates from the
architecture plan to evaluate the full question workflow.

Record the date, account availability, observed model IDs, input/output token
limits, routing accuracy, citation and count failures, embedding recall@5,
mean reciprocal rank, answer support scores and elapsed times. Record region
and HR data handling approval before selecting a pilot configuration.
