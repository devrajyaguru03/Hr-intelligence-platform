# Operational telemetry — DEV-104

The API and ingestion worker collect content-free operational timelines. API
traces use the server-generated `X-Correlation-ID`; ingestion attempts share the
durable job ID as correlation identity, with a unique trace ID per attempt so
retries do not overwrite one another. Audit events remain a separate,
durable, fail-closed security record. Telemetry is optional and fail-open.

## Configuration

Cloud export is disabled by default. To enable it, supply these variables through
the process environment or your secret manager:

```text
HR_TELEMETRY_ENABLED=1
LANGSMITH_PROJECT=hr-intelligence
```

Supply `LANGSMITH_API_KEY` privately. Never paste keys into chat, command history,
test fixtures or documentation. Rotate any key disclosed in chat. These entry
points do not load `.env` files; the launcher must inject the environment.
No dependency changes are required.

Keep automatic `LANGSMITH_TRACING` disabled. The application also explicitly
disables raw framework tracing around model and graph calls, even if a launcher
enables that setting. Do not add automatic tracing callbacks: only the injected
metadata callback is approved. There is no content-export mode in this feature.

## What operators see

Structured `operation` and `operation_span` INFO log records contain correlation
ID, fixed operation/role names, terminal outcome, duration, span counts and
provider-reported token counts. Configure the deployment's structured log handler
to retain these extra fields. Aggregate durations into latency distributions and
outcomes into failure/partial-answer rates. `telemetry_export_failed` and
`telemetry_dropped` expose exporter availability and queue overload.

LangSmith receives routing/agent/tool/ingestion spans, fixed prompt/model/chunker
revisions, embedding dimensions and numeric usage, with empty inputs/outputs.
Cost calculation uses LangSmith's pricing configuration for the recorded model
and usage. Missing provider usage or an unknown price stays unknown; application
code never estimates token counts, embeds prices or claims zero cost. Cache hits
do not create embedding model-call spans. Failed attempts have no known usage
unless the provider reported it before failure.

The callback selects only approved names and numeric usage. It never retains
questions, answers, document passages, vectors, SQL filters/results, tenant or
principal IDs, arbitrary nested metadata, tool arguments, attachments or raw
exceptions. The exporter revalidates records and reconstructs every outbound
field. SDK input/output hiding and disabled runtime-environment collection provide
additional protection. The endpoint is fixed to verified-TLS
`https://api.smith.langchain.com`; redirects, ambient proxies and retries are off.

Each trace retains at most 256 spans. Additional spans increment `dropped_spans`.
The background queue holds at most 32 traces. A full queue drops a trace and emits
a safe count; application processing does not wait for the exporter. Transport
calls have a two-second timeout. Shutdown allows 2.5 seconds for export; remaining
telemetry may be lost when the process exits. This is not a durable delivery
guarantee. A long ingestion job can therefore have a truncated timeline.

## Verification and troubleshooting

Run offline privacy, isolation, graph wiring and outage checks with:

```sh
uv run --locked pytest -q tests/unit/test_operational_telemetry.py tests/contract/test_telemetry_composition.py
```

The tests use synthetic markers and fake cloud clients; they do not contact
LangSmith or paid model services. Check exporter failure/drop counts and privately
verify environment injection if traces are missing. Do not enable raw payload
logging to investigate. Use an approved synthetic operation for a live smoke
check; cloud verification requires a valid replacement key and separate approval.

## Verification results — 2026-12-03

DEV-104 implementation and deterministic acceptance checks are complete. The full
Linux regression run used the existing dependency-only `hr-dev102-tests` image
and disposable PostgreSQL 17/pgvector with generated, separate role credentials.
Repository source was mounted read-only; `.env` and `.git` were not mounted.
The disposable database was removed after testing.

| Category | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| Unit, including root health/connector unit checks | 1,052 | 0 | 0 |
| Integration, including four real-role connector checks | 331 | 0 | 0 |
| Contract, including connected telemetry checks | 44 | 0 | 0 |
| Full regression (the same run, not additional tests) | 1,427 | 0 | 0 |

The regression command was `uv run --locked --no-sync pytest -q --tb=short
-p no:cacheprovider --junitxml=/results/regression.xml`, run in the isolated Linux
test environment. It completed in 60.06 seconds. Existing upstream deprecation
and JUnit `record_property` compatibility warnings remain. No tests were skipped.
`uv pip check` also passed locally for all 146 installed packages, and
`git diff --check` passed. No linter/type checker is configured; none was added.

Sanitized local evidence: `/private/tmp/hr-dev104-results/regression.txt` and
`/private/tmp/hr-dev104-results/regression.xml`. The owner can attach these to
their eventual PR; no branch, commit, push, PR or Linear update was created.
No eval needed because the change instruments execution without changing prompts,
routing rules, retrieval semantics or answer generation. No paid provider or live
LangSmith request was made. A live synthetic smoke check is a suggested follow-up
after the exposed key is rotated and a replacement is injected privately.
