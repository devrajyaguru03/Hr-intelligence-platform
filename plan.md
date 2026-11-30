# Company Intelligence Platform architecture

**Design decision.** Build a modular Python application with two Deep Agents. The Document Agent answers from authorized PDF passages. The SQL Agent answers from curated HR reporting views. A bounded LangGraph workflow can use either or both for a single question. For example, “What is our leave policy, and how many people used leave last quarter?” needs a policy citation and a dated aggregate. The response must identify which evidence supports each claim.

**Implementation boundary.** The repository currently provides FastAPI liveness, local PostgreSQL 17 with pgvector, and the four connection adapters described below. The remaining components are a target design. The first release assumes searchable PDFs, one reporting database, independent question runs, and an existing company identity provider. Scanned PDFs receive an explicit unsupported status. Finance, attendance, or other HR records enter through administrator-curated reporting views. PDF upload is the only ingestion interface.

## High-level design

```mermaid
flowchart TB
    UI["Streamlit · ask / upload / status"] -->|authenticated HTTPS| API["FastAPI · identity and permissions"]
    API --> Q["LangGraph question workflow"]
    Q --> D["Document Deep Agent"]
    Q --> S["SQL Deep Agent"]
    D --> R["Search passages and fetch pages"]
    S --> A["Reporting catalog and validated query compiler"]
    R --> V[("PostgreSQL · active PDF chunks + pgvector")]
    A --> B[("PostgreSQL · approved HR reporting views")]
    D --> F["Validate evidence and compose answer"]
    S --> F
    F -->|answer, citations, data period| API
    API -->|submit PDF and job| J[("PostgreSQL · document versions and jobs")]
    J --> W["Worker · LangGraph PDF ingestion"]
    W -->|extract, chunk, embed, publish| V
    Q -.-> T["LangSmith · sanitized traces"]
    W -.-> T
    E["Versioned evaluation cases"] -->|exercise API and worker| H["Evaluation runner"]
    H -->|scores and regressions| T
```

The three database symbols are logical areas of one PostgreSQL deployment. FastAPI and the worker share application code and deploy from the same image with different entry points. Streamlit holds a user session and calls the API. PostgreSQL is the durable handoff between uploads and the worker. This lets ingestion restart during a chat request and keeps parsing and embedding outside the API latency budget.

## Question flow and agent boundaries

1. FastAPI validates an OIDC access token against issuer, audience, expiry and signing keys. Resolve tenant, principal and capabilities from verified identity and membership. Give the graph an immutable request context and a generated run ID.
2. A typed routing node emits `document | sql | both | clarify`. An explicit UI mode can select a branch. For automatic routing, use a structured-output LangChain model call and check the route against permissions. Ambiguous dates, metrics or entities produce a clarification.
3. Construct two Python SDK agents with `create_deep_agent`. Each gets a role prompt, model adapter, private run-scoped scratch space and its own tool allowlist. Disable default general-purpose delegation and shell access. Verify the effective tool list after SDK middleware loads. Model access to production files, credentials or process environment is outside the tool contract. [Deep Agents SDK](https://docs.langchain.com/oss/python/deepagents/overview) · [Harness configuration](https://docs.langchain.com/oss/python/deepagents/profiles)
4. The Document Agent can call `search_passages(query, k)` and `get_page(document_version_id, page)`. The adapter checks active version, tenant and document access on every read, including follow-up page fetches. Embed the question with the active index profile. Start with exact cosine search over authorized candidates. Introduce an HNSW cosine index only after measuring filtered recall and latency. [pgvector search and indexing](https://github.com/pgvector/pgvector)
5. The SQL Agent can call `list_metrics()` and `run_report(metric, dimensions, filters, period)`. A versioned catalog defines headcount, leave usage, allowed groupings, units, time zone and minimum publishable group sizes. A compiler maps catalog IDs to static SQL identifiers and binds values as parameters. Reject unknown fields, unsupported joins and missing periods before execution. This deliberately bounds the questions the SQL Agent can answer. A report outside the catalog produces an unsupported-metric response.
6. For a mixed question, run both branches with the same context, merge by evidence ID, then synthesize with a single model call. The verifier checks that each cited passage belongs to the current authorized result set and each number matches the referenced metric result and unit. Preserve source date, period and query time. If one branch times out, return a labeled partial answer. If a claim lacks support, omit it or abstain.

**State contract.** The graph carries `run_id, question, route, document_evidence[], report_evidence[], branch_errors[], answer, status`. Each branch writes its own output. A document evidence item carries version ID, one-based page, chunk ID and excerpt. A report evidence item carries metric ID, filters, period, unit, result and observation time. Credentials and pools stay in injected dependencies. Use request-local graph state for v1. A new question starts a new run, and durable ingestion recovers through job records.

**Initial execution budgets.** Allow four tool calls per agent, one bounded correction for an invalid tool argument within that budget, at most eight passages and 100 aggregate rows per report. Set a 30-second request deadline and a five-second database statement timeout. Cancel outstanding branches at the deadline and release connections before calling a model.

## PDF ingestion and recovery

```mermaid
flowchart LR
    U["Validate PDF and hash bytes"] --> Q["Commit version, bytes and job"]
    Q --> L["Lease job"]
    L --> P["Extract text by page"]
    P --> C["Chunk with page anchors"]
    C --> E["Reuse or compute embeddings"]
    E --> S["Stage version and validate counts"]
    S --> A["Publish active version atomically"]
    P -->|encrypted or unreadable| F["Terminal status and reason"]
    E -->|transient provider error| R["Backoff and retry"]
    R --> L
```

- Stream uploads under a configurable byte limit (initially 10 MiB), check the PDF signature, then validate structure in a resource-limited worker. Enforce page, decompressed text, memory and wall-time limits. Report password protection or image-only pages explicitly. A partial extraction must expose its page coverage.
- Store bounded original PDFs as PostgreSQL `bytea` for the pilot. Commit bytes, version metadata and job in one transaction. Deduplicate on tenant, document, content hash and indexing profile. A changed embedding model, dimension or chunker version gets a new profile. Monitor database growth and backup duration before adopting external object storage.
- Claim queued jobs in a short transaction using `FOR UPDATE SKIP LOCKED`. A narrow claim operation returns a job ID, trusted scope, lease token and expiry. Renew the lease while running. Fence writes and completion with the current lease token. On restart, reclaim expired jobs. Use bounded backoff for transient failures and record a terminal reason after the final attempt.
- Keep chunk boundaries inside each page. Start at 600 tokens with 80-token overlap, retaining original page and ordinal. Cache embeddings by tenant, normalized text hash and profile; permission checks always use the owning document. Upsert staged chunks on a stable version/page/ordinal key. Never hold a database transaction open during model calls.
- Publish only after expected and indexed chunk counts agree. Lock the document, verify the candidate is still the latest requested version and the document is live, switch the active pointer, and mark the job complete in one transaction. Superseded or failed jobs leave the prior version readable. Revocation and soft deletion take effect at read time. A retention worker purges obsolete bytes, chunks and unreferenced embeddings under the configured retention period.

## Storage and database connectors

| Object | Keys, relationships and access |
| --- | --- |
| `app.documents` and `app.document_acl` | Composite tenant/document key, title, latest requested version, active version, deletion time. ACL keyed by tenant, document and principal or group. |
| `app.document_versions` | Tenant, document, version, SHA-256, immutable bytes, profile, uploader, extraction coverage. Unique document/hash/profile tuple. Foreign keys include tenant and document. |
| `app.ingest_jobs` | Job ID, version FK, state, attempt, retry time, lease token, expiry, failure code. One job per version. Index claimable state and next attempt. |
| `search.embeddings` and `search.chunks` | Cache vector of fixed profile dimension. Chunks link version/page/ordinal to text and a tenant-scoped embedding FK. Index tenant/version/page. Build a parallel index generation for a dimension change. |
| `reporting.*` | Curated aggregate inputs and approved views. DBA owns definitions, HR data owner approves metric semantics. Apply tenant RLS to source relations and choose view security semantics explicitly. Test visibility through the actual reporting login. |
| `app.audit_events` | Run ID, pseudonymous actor reference, action, outcome, latency, evidence IDs, timestamp. Append-only access, retention policy, restricted operator reads. |

**Runtime connector implementation.** `src/hr_intelligence_platform/adapters/postgres.py` provides one pool per role. Credentials come from process secrets. Vector adapters register during connection setup. Each transaction binds verified tenant and principal using transaction-local settings and resets on exit. Both read paths use read-only transactions. The following grants and row policies belong to the migration milestone. Connector tests cover transport, transaction scope and vector adaptation. [Psycopg pooling](https://www.psycopg.org/psycopg3/docs/advanced/pool.html)

| Environment variable | Consumer | Required database capability |
| --- | --- | --- |
| `APP_DATABASE_URL` | FastAPI upload/status/audit | Manage authorized metadata, create versions/jobs, read status, append audit events. |
| `INGEST_DATABASE_URL` | Worker | Execute narrowly granted cross-tenant claim/reclaim operation, then read leased PDF and stage/publish within assigned tenant. |
| `RETRIEVAL_DATABASE_URL` | Document tools | Select authorized active passages and embeddings through the retrieval surface. |
| `REPORTING_DATABASE_URL` | SQL tools | Select approved reporting views with enforced tenant/metric scope. |

Provision four distinct non-owner logins without superuser or RLS bypass. Use a separate deployment identity for migrations. Enable and force row-level security on tenant tables. Policies check both tenant and document grants where applicable. Restrict schema creation, routine execution and search paths. For the worker's privileged claim routine, fix its search path, revoke public execution and return only leased work. Agent tools expose typed operations, never raw connection objects. A transaction setting is trusted only because application-controlled SQL sets it.

At startup, construct only the pools the process needs, call `pool.open(wait=True)`, and close all pools on shutdown or partial startup failure. Use synchronous adapters in FastAPI sync handlers or a bounded thread pool. Size total connections as replicas × processes × per-role pool size, with headroom for migrations and operations. Production DSNs require TLS with certificate verification. Compose bootstrap credentials are local administration credentials.

## API and UI contract

| Endpoint | Behavior |
| --- | --- |
| `GET /health` | Existing process liveness. |
| `GET /ready` | Planned readiness check for required pools, schema revision and vector extension. Return 503 while unavailable. |
| `POST /v1/questions` | Accept question and optional mode. Return run ID, route, status, answer, citations and report evidence. Status distinguishes complete, partial, clarification and insufficient evidence. |
| `POST /v1/documents` | Multipart PDF and optional authorized document ID for revision. Return 202 with document, version and job IDs. Duplicate submissions return the existing job. |
| `GET /v1/jobs/{id}` | Return progress, extraction coverage or terminal reason after authorization. |
| `GET /v1/documents/{id}/versions/{version}/pages/{page}` | Resolve a citation to an authorized page excerpt. Recheck access and version visibility when the user opens the citation. |
| `DELETE /v1/documents/{id}` | Authorized soft deletion removes retrieval visibility immediately. |

Streamlit provides **Ask** and **Documents** views. Show policy page references and report period/units separately beneath an answer. Poll ingestion status with backoff. Retain the submitted job ID across Streamlit reruns. Keep user tokens server-side per session. Never use a shared Streamlit cache for HR results. Map invalid upload types to 415, oversized files to 413, unavailable providers to 503, and inaccessible object IDs to 404. Include a correlation ID in errors.

## Low-level modules and dependency rules

Target layout, with directories introduced when the corresponding vertical slice ships:

```text
src/hr_intelligence_platform/
  main.py                    FastAPI app and lifespan composition
  ui/streamlit_app.py        Ask, upload, status and citations
  ui/api_client.py           Typed HTTP client
  api/{questions,documents,auth}.py
  domain/{identity,evidence,metrics}.py
  application/{ports,ask,ingest}.py
  graphs/{questions,pdf_ingestion}.py
  agents/{document,sql}.py
  adapters/postgres.py       Role-specific pools (implemented)
  adapters/{documents,reports,jobs,models,telemetry}.py
  worker.py                  Claim jobs and invoke ingestion graph
migrations/                  Ordered PostgreSQL schema, grants, RLS
evals/{datasets,evaluators,run.py}
tests/{unit,integration,contract}/
docker/postgres/init/001-enable-pgvector.sql
compose.yaml
```

| Small application port | Contract and production adapter |
| --- | --- |
| `PassageReader` | `search(scope, query, k)`, `page(scope, ref)` return typed passage evidence from PostgreSQL. |
| `ReportReader` | `catalog(scope)`, `run(scope, report_spec)` return approved metrics and structured rows. |
| `DocumentWriter` / `JobStore` | Submit a version and job atomically, claim work, stage results, publish or fail using lease tokens. |
| `Embedder` | Embed a bounded batch for a named profile and validate output count and dimensions. |
| `AnswerModel` | Route or synthesize typed responses. Inject the configured LangChain chat model into each Deep Agent factory. |

Keep business types independent of FastAPI, Streamlit, LangGraph and psycopg. Tool functions adapt model arguments into application commands. Application services depend on capability-specific Python protocols. Inject concrete adapters at the API and worker entry points. Adding a metric extends the catalog and its tests. Replacing a model adapter must preserve the same output and failure contracts. These boundaries give each component one reason to change and allow deterministic fakes in tests.

## Technology and developer environment

| Area | Choice |
| --- | --- |
| User interface and API | Streamlit, HTTPX, FastAPI, Pydantic, Uvicorn |
| Agent runtime | Python Deep Agents SDK, LangChain model/tool interfaces, LangGraph StateGraph for questions and ingestion |
| Models | Start with the existing Google GenAI LangChain integration for chat and embeddings. Pin model IDs, embedding dimension, region and prompt revision after a benchmark and HR data-processing review. |
| Persistence | PostgreSQL 17, pgvector, psycopg 3 pools, versioned SQL migrations with a revision ledger and deployment lock |
| Extraction | pypdf and a token-aware, page-preserving chunker |
| Quality and operations | pytest, LangSmith datasets/experiments/tracing, structured application logs, database and worker metrics |
| Local workflow | VS Code with Python and Docker extensions, or an equivalent Python IDE. Select the uv environment. Use Docker Compose for PostgreSQL, uv for the lockfile and test commands, Git and CI for reviews. |

**Scope cleanup.** Direct LangChain tools replace MCP servers. A PostgreSQL job table handles asynchronous ingestion. LangSmith handles evaluation experiments. The dependency manifest drops FastMCP, DeepEval, the alternate Groq provider and persistent chat checkpoints. Add and lock Deep Agents and Streamlit when implementing their first slices, verifying Python compatibility in CI. Use the existing `/health` test throughout migration.

## Observability and LLM evaluations

LangGraph defines workflow boundaries. LangSmith traces the route, each invoked agent, tool calls, model calls and ingestion stages under a correlation ID. Record stage duration, model/profile revision, token counts, result count and terminal outcome. Redact at the exporter before transmission, including nested model/tool inputs, outputs, errors and metadata. Production tracing starts metadata-only. Track queue age, stuck leases, parse failures, retrieval latency, database saturation, model spend and partial-answer rate. Telemetry export failures must allow the request to complete. [LangSmith evaluation types](https://docs.langchain.com/langsmith/evaluation-types)

Create a versioned synthetic two-tenant fixture with conflicting policies, revoked documents, duplicate uploads and a small reporting ledger with known totals. Store expected route, page references, numeric values, allowed principal and expected outcome per case. Hold back a release split. Run evaluations through the public API and worker so regressions in retrieval, execution and final wording appear in the same experiment.

| Layer | Evaluation and proposed initial gate |
| --- | --- |
| Ingestion | Fixed PDFs with known pages, duplicates, revised pages, damaged files and interrupted jobs. All expected page mappings, idempotency and active-version assertions pass. |
| Routing and retrieval | Score route accuracy and recall@5 against labeled evidence. Initial targets ≥95% and ≥90% respectively. Report mixed questions separately. |
| SQL and access | Compare typed results to independently computed fixture totals. All critical metrics, prohibited operations, cross-tenant and revoked-access cases pass. |
| Answer quality | Verify cited IDs and numeric claims in code. A rubric-based LLM judge scores claim support, completeness and appropriate abstention using only permitted evidence. Initial target ≥95% supported claims, with zero fabricated citation IDs. |
| End to end | Replay single-source, mixed, partial-outage and clarification cases. Measure p95 latency and cost per successful answer against the last accepted release on the same dataset. |

Run deterministic checks on every PR; run the fixed model suite for model, prompt, tool, schema or chunking changes and before release. Record seed fixture, dataset version, prompt hash, model ID, package lock and per-case failures. Repeat variable cases three times. Calibrate the judge against human-labeled HR examples and review disagreements. Set latency and spend limits from pilot measurements. Block promotion on any access failure or critical numerical error. Review sampled, approved redacted traces online and turn confirmed failures into offline regression cases. Use synthetic content when the judge needs text unavailable in metadata-only production traces.

## Delivery sequence and acceptance

| Milestone | Deliverable | Exit evidence |
| --- | --- | --- |
| 1. Data foundation | Migrations, four scoped logins, ACL/RLS, schema revision check, trusted identity and pool lifecycle. | Two-tenant tests run under each actual login, including denied reads, pool reuse and rollback. Restore a backup to a fresh database. |
| 2. PDF vertical slice | Upload route, worker graph, staged publication, authorized passage lookup and Documents UI. | Upload the same PDF twice, replace it during indexing, kill a worker, recover, revoke access and inspect the exact cited page. |
| 3. Two-agent vertical slice | Deep Agent factories, question graph, metric compiler, Ask UI, bounded synthesis and evidence verification. | Policy-only, metric-only and mixed questions return expected evidence. A database outage yields an explicit partial result for a mixed question. |
| 4. Release | LangSmith experiments and redaction checks, container builds, CI gates, health/readiness, runbooks and pilot performance baseline. | Pin accepted versions, pass held-out evals, verify trace redaction, rehearse rollback and pass load tests with simultaneous uploads and questions. |

Deploy Streamlit behind authenticated HTTPS, the API on a private application network, and PostgreSQL on private storage with encrypted backups and point-in-time recovery. Run schema migrations once per release, then roll out compatible API and worker images. Roll back code against additive schema changes; retain the previous index generation until the new profile passes retrieval evals. Assign an operator to failed jobs and a data owner to reporting semantics, document retention and authorization review.
