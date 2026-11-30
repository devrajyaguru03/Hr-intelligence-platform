# HR Intelligence Platform

A multi-tenant AI assistant for company leaders. Ask questions in plain English and get evidence-grounded answers from business data and company documents.

> **Project status:** Early development. FastAPI provides a `/health` endpoint, and Docker Compose provides local PostgreSQL with pgvector. The architecture below describes the intended full implementation.

## Local database setup

Install and start [Docker Desktop for Mac](https://docs.docker.com/desktop/setup/install/mac-install/), which includes Docker Compose. Run these commands from the repository root.

Create your local configuration once:

```bash
cp .env.example .env
```

Open `.env` and set `POSTGRES_PASSWORD` to a nonempty local password. If you already initialized the database, use its existing password. `.env` is ignored by Git; `.env.example` contains only shareable settings. Compose reads `.env` automatically. The defaults are database `hr_intelligence`, user `hr_dev`, and host port `5432`.

Start PostgreSQL and wait until it is healthy:

```bash
docker compose up -d --wait
docker compose ps
```

The database is available at `127.0.0.1:5432`. If that port is occupied, change `POSTGRES_PORT` in `.env`. Data is stored in the `postgres_data` named volume. The initialization SQL enables pgvector automatically only when this volume is first initialized.

Connect using the container's PostgreSQL client (no local client installation needed):

```bash
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

At the SQL prompt, check the extension and a vector operation:

```sql
SELECT extversion FROM pg_extension WHERE extname = 'vector';
SELECT '[1,2,3]'::vector <-> '[1,2,3]'::vector AS distance;
```

Expect extension version `0.8.7` and distance `0`. Enter `\q` to exit. For a database initialized before the SQL mount was added, apply the script without removing data:

```bash
docker compose exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < docker/postgres/init/001-enable-pgvector.sql
```

Restart, inspect logs, or stop the database:

```bash
docker compose restart postgres
docker compose up -d --wait
docker compose logs postgres
docker compose down
```

`docker compose down` preserves the named volume for the next startup. Adding `--volumes` deletes the database data. Changing credentials in `.env` does not update credentials in an existing database; keep the original values unless you also change them in PostgreSQL.

To check persistence, create a small table in `psql`:

```sql
CREATE TABLE local_persistence_check (id integer PRIMARY KEY);
INSERT INTO local_persistence_check VALUES (1);
```

Exit `psql`, run the restart commands above, reconnect, and confirm the row remains before removing the test table:

```sql
SELECT * FROM local_persistence_check;
DROP TABLE local_persistence_check;
```

## What it will do

- Answer questions using read-only SQL analytics, company documents, or both.
- Cite document sources and explain the evidence behind results.
- Route work through a bounded LangGraph workflow with specialized planning, SQL, retrieval, and answer steps.
- Connect tools through MCP, including a tenant-aware document server and a restricted PostgreSQL server.
- Process PDF uploads incrementally: unchanged sections reuse existing chunks and embeddings.
- Keep company data isolated with tenant-aware authorization across queries, documents, jobs, and agent state.
- Evaluate answer quality and safety before release and monitor behavior in production.

## Architecture

```mermaid
flowchart TB
    CEO["CEO / authorized employee"] --> UI["Web chat"]
    UI --> API["FastAPI<br/>Authentication and tenant context"]
    API --> GRAPH["LangGraph orchestrator"]

    GRAPH --> ROUTE["Route question"]
    ROUTE --> SQLAGENT["SQL agent"]
    ROUTE --> DOCAGENT["Document agent"]
    SQLAGENT --> SQLMCP["Read-only SQL MCP"]
    SQLMCP --> DB["Company PostgreSQL<br/>Approved reporting views"]
    DOCAGENT --> DOCMCP["Tenant-aware document MCP"]
    DOCMCP --> SEARCH["Hybrid search"]
    SEARCH --> INDEX["PostgreSQL<br/>pgvector + full-text"]
    DB --> ANSWER["Verify evidence and compose cited answer"]
    INDEX --> ANSWER
    ANSWER --> UI

    PDF["PDF upload / source change"] --> JOB["Durable ingestion job"]
    JOB --> DIFF["Parse, compare sections, and chunk changes"]
    DIFF --> EMBED["Reuse cached embeddings or embed changed chunks"]
    EMBED --> INDEX
    PDF --> RAW["Versioned object storage"]
    GRAPH --> CHECKPOINT["Tenant-scoped checkpoints"]
    API -.-> OBS["Audit, metrics, and traces"]
```

## Data freshness and incremental indexing

The ingestion pipeline identifies a document by stable source ID, checks its content hash, and parses changed files to find modified sections. It reuses chunks and embeddings for unchanged text, then stages and atomically publishes the new document version. A failed job leaves the previous complete version active.

New rows in a connected business database are queried directly; they do not trigger document re-indexing. Records explicitly selected for document retrieval can use record-level change events. Schema changes require a schema catalog refresh.

A changed PDF may need to be parsed again to find what changed. The goal is to avoid re-chunking and re-embedding unchanged content, not to promise that every source can be diffed without reading it.

## Planned technology

- **API:** Python and FastAPI
- **Agent orchestration:** LangGraph
- **Storage and search:** PostgreSQL, pgvector, and PostgreSQL full-text search
- **Jobs:** PostgreSQL-backed durable job table and background workers for the pilot
- **MCP:** Official Python SDK with custom, least-privilege servers
- **Local development:** Docker Compose, PDF uploads, and sample PostgreSQL data
- **Production direction:** Private object storage, authenticated HTTPS, managed PostgreSQL, backups, and monitored workers
- **Models:** Configurable hosted LLM and embedding APIs

Connector subscriptions are not required for the initial PDF and sample PostgreSQL prototype. Hosted model APIs and production hosting may have costs.

## Security principles

- Derive tenant identity from authenticated requests; never trust a model-generated tenant ID.
- Enforce authorization in the API, retrieval layer, MCP tools, and database permissions.
- Use dedicated read-only database credentials and approved reporting views.
- Validate generated SQL, apply timeouts and result limits, and reject writes.
- Treat retrieved documents and tool outputs as untrusted input.
- Redact secrets and sensitive content from logs; keep an audit trail for tool use.
- Apply deletions and permission revocations to retrieval immediately, with physical cleanup handled asynchronously.

## Development status

The implementation is planned in phases:

1. Tenant-aware foundation, local development environment, PDF upload, and read-only SQL MCP.
2. LangGraph question workflow, hybrid retrieval, citations, and incremental ingestion.
3. Authorization hardening, retries, auditability, evaluations, and production readiness.

## Evaluation

The project will maintain a versioned set of representative questions with expected SQL results, relevant document passages, and expected clarification or refusal behavior. Pre-release checks will cover SQL correctness, retrieval quality, citation accuracy, groundedness, routing, prompt injection, and cross-tenant isolation. Production monitoring will track ingestion lag, errors, latency, tool failures, and model cost.

## Repository

Implementation issues and milestones are tracked in the [Linear project](https://linear.app/dev-rajyaguru/project/hr-intelligence-platform-3b2868bd81e7).
