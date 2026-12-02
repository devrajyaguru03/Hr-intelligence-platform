# Company Intelligence Platform

A company intelligence assistant designed to answer questions using authorized PDF documents and structured business data. The target system combines two Deep Agents with a Streamlit frontend, FastAPI backend and PostgreSQL with pgvector.

## Development status

The current implementation includes a FastAPI health endpoint, Docker Compose for PostgreSQL 17 with pgvector, role-specific connection adapters, ordered schema migrations, database authorization policies, and OIDC authentication dependencies. Streamlit, the two Deep Agents, ingestion workflows and data API routes are planned milestones.

## Target architecture

```mermaid
flowchart TB
    UI["Streamlit"] --> API["FastAPI · identity and authorization"]
    API --> G["LangGraph question workflow"]
    G --> D["Document Deep Agent"]
    G --> S["SQL Deep Agent"]
    D --> V[("Authorized PDF passages · pgvector")]
    S --> R[("Approved reporting views · PostgreSQL")]
    D --> A["Verify evidence and compose answer"]
    S --> A
    A --> API
    API --> J[("PostgreSQL · PDF ingestion jobs")]
    J --> W["LangGraph worker · extract, chunk, embed"]
    W --> V
    G -.-> L["LangSmith · tracing and evaluations"]
    W -.-> L
```

The Document Agent retrieves PDF passages with page citations. The SQL Agent queries approved reporting metrics. LangGraph coordinates questions that need either source or both. A separate worker processes PDF uploads and publishes complete document versions.

The local `docs/plan.md` covers the high-level and low-level design, database schema and roles, module boundaries, evaluation gates and delivery milestones.

[V1 pilot scope and release targets](v1-pilot-scope.md) records the proposed question scope, reporting definitions, accountable reviewers and release targets for DEV-76. Business review and approval are pending.

## Technology

| Component | Choice |
| --- | --- |
| Frontend | Streamlit |
| Backend | FastAPI and Uvicorn |
| Agent framework | Deep Agents SDK and LangChain |
| Workflows | LangGraph |
| Database and vector search | PostgreSQL 17 and pgvector |
| Database access | psycopg 3 connection pools |
| PDF extraction | pypdf |
| Observability and evaluations | LangSmith |
| Development | Python, uv, Docker Compose and pytest |

## Run the current API

Install Python compatible with `pyproject.toml` (>=3.13, <3.16) and uv. From the repository root, run

```bash
uv sync --locked --dev
uv run uvicorn hr_intelligence_platform.backend.main:app --reload
```

Open [API documentation](http://127.0.0.1:8000/docs) or request `GET http://127.0.0.1:8000/health`. A healthy process returns `{"status":"ok"}`. This endpoint checks API liveness.

## Database pool operation

[Database pool lifecycles](database-pools.md) explains role configuration, TLS,
startup/shutdown cleanup, synchronous work limits and connection budgeting.

## Model configuration

[DEV-79 model setup and synthetic benchmark](model-benchmark.md) covers optional Google models, Groq chat failover, and how to compare candidates before the pilot.

## Tests

```bash
uv pip check
uv run --locked pytest -q
```

CI runs on pushes and pull requests using Python 3.13, 3.14 and 3.15, matching
`requires-python`. It uses uv 0.12.10, a locked install and `uv pip check`.
A stale lockfile or incompatible installed packages fails the job. To repeat a
matrix entry locally, choose its Python version explicitly.

```bash
uv sync --locked --dev --python 3.13
uv pip check
uv run --locked pytest -q -m "not integration"
```

Repeat with 3.14 and 3.15 to verify the full range. CI runs without database or
model credentials. The integration marker selects live database checks, while
the default test command skips them unless explicitly enabled. Provision four
distinct non-owner, non-superuser logins with no RLS bypass in a dedicated test
database, then supply their DSNs through the process environment.

```bash
HR_RUN_DB_TESTS=1 uv run --locked pytest -q -m integration
```

The connector checks verify transaction identity, read-only roles, pgvector
decoding and tenant-setting cleanup. DEV-82 adds separate actual-login authorization
tests; see [database authorization](database-authorization.md). Missing role configuration fails with
the setting name. Keep credentials out of command history and diagnostic output.

Database integration tests require `HR_RUN_DB_TESTS=1` and the four role DSNs below in the test process environment. Use a dedicated test database with pgvector enabled and provisioned test logins.

| Environment variable | Connection role |
| --- | --- |
| `APP_DATABASE_URL` | Application metadata and jobs |
| `INGEST_DATABASE_URL` | PDF ingestion and vector writes |
| `RETRIEVAL_DATABASE_URL` | Authorized document reads |
| `REPORTING_DATABASE_URL` | Approved reporting reads |

The connectors bind tenant and principal IDs per transaction. Retrieval and reporting transactions are read-only. Database grants and row policies are implemented. DEV-83 adds verified identity and capability dependencies; attach them before exposing data endpoints. See [authentication setup](authentication.md) for provider configuration, membership provisioning, revocation and key rotation.

### DEV-77 verification evidence

On 2026-11-30, fresh temporary environments on macOS ARM64 installed from
`uv.lock` using uv 0.12.10 on Python 3.13.3, 3.14.9 and 3.15.0.
Each environment passed `uv pip check` and `uv run --locked pytest -q`
with **17 passed and 4 integration tests skipped**. Python 3.14 and 3.15
emitted upstream LangSmith deprecation warnings.

On 2026-12-01, live checks against the local PostgreSQL 17 + pgvector container
passed using a dedicated `hr_dev77_test` database and four restricted test logins.
Integration tests passed 4/4, unit checks passed 17/17, and the full regression
suite passed 21/21 with zero skipped tests on Python 3.15. Upstream LangSmith
deprecation warnings remain. The owner confirmed successful GitHub Actions runs,
including the merged pull request on main.

Generated local test connection settings are stored privately in Git-ignored
`.env.test`. To rerun from the repository root in a terminal, load this trusted
local configuration into a subshell so its values are exported only for the test.

```bash
(
  set -a
  source .env.test
  set +a
  HR_RUN_DB_TESTS=1 uv run --locked pytest -q
)
```

These logins have connection and schema-usage privileges for connector smoke
tests. Data-access grants and tenant authorization policies are part of the
subsequent data-foundation work.

## Local database setup

[PostgreSQL migration runbook](migrations.md) explains the DEV-81 schema,
deployment-only runner, revision checks, isolated database tests and recovery.
[Database authorization setup](database-authorization.md) covers DBA provisioning,
scoped grants, row policies and actual-login tests. Writes outside the audit ledger
remain denied to direct runtime SQL. [PDF upload and status APIs](document-uploads.md)
provide narrowly permitted transactional submission and soft deletion (DEV-86).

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

## Repository layout

```text
src/hr_intelligence_platform/
  frontend/                  Package for the planned Streamlit UI and HTTP client
  backend/
    main.py                    FastAPI entry point
    adapters/postgres.py       Role-specific PostgreSQL connectors
    api/                     HTTP contracts and errors
    application/             Application interfaces
    domain/                  Business types
    worker.py                Ingestion worker dependencies
tests/                       Health and connector checks
docker/postgres/init/         pgvector initialization
compose.yaml                 Local PostgreSQL service
docs/README.md               Project overview and setup
docs/plan.md                 Local architecture and implementation plan
docs/AGENTS.md               Local coding agent instructions
```

## Project tracking

See [readiness, safe errors and audit outcomes](readiness-and-errors.md) for
health probes, correlation IDs, secure request logging and deployment checks.

See [resumable PDF ingestion](pdf-ingestion.md) for the worker command, durable
batch recovery, indexing profiles, migration 0007 and security boundaries.

See [bounded PDF extraction and chunking](pdf-extraction.md) for parser limits,
page coverage, offline Google tokenizer setup and ingestion integration.

[GitHub repository](https://github.com/devrajyaguru03/company-intelligence-platform) · [Company Intelligence Platform on Linear](https://linear.app/dev-rajyaguru/project/company-intelligence-platform-a21d4df33fa0)

The delivery sequence covers the data foundation, PDF ingestion, two-agent question workflow and production release with evaluation gates.
