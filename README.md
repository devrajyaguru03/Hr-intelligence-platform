# HR Intelligence Platform

A multi-tenant AI assistant for company leaders. Ask questions in plain English and get evidence-grounded answers from business data and company documents.

> **Project status:** Early development. FastAPI provides a `/health` endpoint, and Docker Compose provides local PostgreSQL with pgvector. The [architecture and implementation plan](plan.md) describes the target system.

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

## Architecture and implementation

[Read the architecture plan and diagrams](plan.md) for the Streamlit frontend, FastAPI backend, Document and SQL Deep Agents, PDF ingestion worker, database roles, and LangSmith release gates.

The current API serves `GET /health`. The PostgreSQL connector module supports application, ingestion, retrieval, and reporting roles. Role provisioning, agent workflows, and the UI are planned milestones.

## Repository

Implementation issues and milestones are tracked in the [Linear project](https://linear.app/dev-rajyaguru/project/hr-intelligence-platform-3b2868bd81e7).
