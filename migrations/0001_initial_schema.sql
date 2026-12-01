-- Deployment-only DDL. No transaction control: the runner owns the transaction.
-- pgvector must be provisioned by the DBA before deployment, as in Compose.
CREATE SCHEMA app;
CREATE SCHEMA search;
CREATE SCHEMA reporting;
REVOKE ALL ON SCHEMA app, search, reporting FROM PUBLIC;

CREATE TABLE app.indexing_profiles (
    tenant_id uuid NOT NULL,
    profile_id uuid NOT NULL,
    model text NOT NULL CHECK (length(btrim(model)) BETWEEN 1 AND 8192),
    dimensions integer NOT NULL CHECK (dimensions BETWEEN 1 AND 16000),
    chunker_version text NOT NULL CHECK (length(btrim(chunker_version)) BETWEEN 1 AND 8192),
    PRIMARY KEY (tenant_id, profile_id),
    UNIQUE (tenant_id, model, dimensions, chunker_version),
    UNIQUE (tenant_id, profile_id, dimensions)
);

CREATE TABLE app.documents (
    tenant_id uuid NOT NULL,
    document_id uuid NOT NULL,
    title text NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 8192),
    latest_requested_version_id uuid,
    active_version_id uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    deleted_at timestamptz,
    PRIMARY KEY (tenant_id, document_id)
);

CREATE TABLE app.document_acl (
    tenant_id uuid NOT NULL,
    document_id uuid NOT NULL,
    subject_kind text NOT NULL CHECK (subject_kind IN ('principal', 'group')),
    subject_id uuid NOT NULL,
    permission text NOT NULL CHECK (permission IN ('read', 'write')),
    granted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id, document_id, subject_kind, subject_id, permission),
    FOREIGN KEY (tenant_id, document_id) REFERENCES app.documents (tenant_id, document_id),
    CHECK (revoked_at IS NULL OR revoked_at >= granted_at)
);

CREATE TABLE app.document_versions (
    tenant_id uuid NOT NULL,
    document_id uuid NOT NULL,
    version_id uuid NOT NULL,
    content_hash bytea NOT NULL CHECK (octet_length(content_hash) = 32),
    pdf_bytes bytea NOT NULL CHECK (octet_length(pdf_bytes) BETWEEN 5 AND 10485760),
    profile_id uuid NOT NULL,
    uploader_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    page_count integer CHECK (page_count > 0),
    extracted_pages integer[] NOT NULL DEFAULT '{}',
    expected_chunk_count integer CHECK (expected_chunk_count >= 0),
    PRIMARY KEY (tenant_id, document_id, version_id),
    UNIQUE (tenant_id, version_id),
    UNIQUE (tenant_id, document_id, content_hash, profile_id),
    UNIQUE (tenant_id, document_id, version_id, profile_id),
    FOREIGN KEY (tenant_id, document_id) REFERENCES app.documents (tenant_id, document_id),
    FOREIGN KEY (tenant_id, profile_id) REFERENCES app.indexing_profiles (tenant_id, profile_id),
    CHECK (substring(pdf_bytes FROM 1 FOR 5) = decode('255044462d', 'hex')),
    CHECK (sha256(pdf_bytes) = content_hash),
    CHECK (array_position(extracted_pages, NULL) IS NULL),
    CHECK (cardinality(extracted_pages) = 0 OR
           (page_count IS NOT NULL AND 1 <= ALL(extracted_pages)
            AND page_count >= ALL(extracted_pages)))
);

ALTER TABLE app.documents ADD CONSTRAINT documents_latest_version_fk
    FOREIGN KEY (tenant_id, document_id, latest_requested_version_id)
    REFERENCES app.document_versions (tenant_id, document_id, version_id);
ALTER TABLE app.documents ADD CONSTRAINT documents_active_version_fk
    FOREIGN KEY (tenant_id, document_id, active_version_id)
    REFERENCES app.document_versions (tenant_id, document_id, version_id);

CREATE TABLE app.ingest_jobs (
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    document_id uuid NOT NULL,
    version_id uuid NOT NULL,
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'running', 'retry', 'complete', 'failed', 'superseded')),
    attempt integer NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_token uuid,
    lease_expires_at timestamptz,
    failure_code text CHECK (failure_code IN
        ('encrypted', 'image_only', 'invalid_pdf', 'limit_exceeded', 'unavailable')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, job_id),
    UNIQUE (tenant_id, document_id, version_id),
    FOREIGN KEY (tenant_id, document_id, version_id)
        REFERENCES app.document_versions (tenant_id, document_id, version_id),
    CHECK ((state = 'running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL
            AND attempt > 0) OR
           (state <> 'running' AND lease_token IS NULL AND lease_expires_at IS NULL)),
    CHECK (state NOT IN ('failed', 'retry') OR failure_code IS NOT NULL)
);
CREATE INDEX ingest_jobs_claimable ON app.ingest_jobs (next_attempt_at, created_at)
    WHERE state IN ('queued', 'retry');
CREATE INDEX ingest_jobs_expired ON app.ingest_jobs (lease_expires_at) WHERE state = 'running';

-- Each vector has the fixed dimension of its immutable profile. The generic
-- vector type permits parallel profile generations without rewriting old data.
CREATE TABLE search.embeddings (
    tenant_id uuid NOT NULL,
    embedding_id uuid NOT NULL,
    profile_id uuid NOT NULL,
    dimensions integer NOT NULL,
    text_hash bytea NOT NULL CHECK (octet_length(text_hash) = 32),
    embedding public.vector NOT NULL,
    PRIMARY KEY (tenant_id, embedding_id),
    UNIQUE (tenant_id, text_hash, profile_id),
    UNIQUE (tenant_id, profile_id, embedding_id),
    FOREIGN KEY (tenant_id, profile_id, dimensions)
        REFERENCES app.indexing_profiles (tenant_id, profile_id, dimensions),
    CHECK (public.vector_dims(embedding) = dimensions)
);

CREATE TABLE search.chunks (
    tenant_id uuid NOT NULL,
    document_id uuid NOT NULL,
    version_id uuid NOT NULL,
    chunk_id uuid NOT NULL,
    profile_id uuid NOT NULL,
    page integer NOT NULL CHECK (page > 0),
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    text text NOT NULL CHECK (length(btrim(text)) BETWEEN 1 AND 8192),
    embedding_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, chunk_id),
    UNIQUE (tenant_id, document_id, version_id, page, ordinal),
    FOREIGN KEY (tenant_id, document_id, version_id, profile_id)
        REFERENCES app.document_versions (tenant_id, document_id, version_id, profile_id),
    FOREIGN KEY (tenant_id, profile_id, embedding_id)
        REFERENCES search.embeddings (tenant_id, profile_id, embedding_id)
);

CREATE TABLE app.audit_events (
    tenant_id uuid NOT NULL,
    event_id uuid NOT NULL,
    run_id uuid NOT NULL,
    actor_ref uuid NOT NULL,
    action text NOT NULL CHECK (action IN
        ('access', 'upload', 'delete', 'denied_access')),
    outcome text NOT NULL CHECK (outcome IN ('allowed', 'denied', 'failed')),
    latency_ms integer NOT NULL CHECK (latency_ms >= 0),
    evidence_ids uuid[] NOT NULL DEFAULT '{}',
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, event_id),
    CHECK (cardinality(evidence_ids) <= 108),
    CHECK (array_position(evidence_ids, NULL) IS NULL)
);
CREATE INDEX audit_events_run ON app.audit_events (tenant_id, run_id, occurred_at);

CREATE FUNCTION app.reject_audit_mutation() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Audit records are append-only';
END;
$$;
CREATE TRIGGER audit_events_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON app.audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION app.reject_audit_mutation();

CREATE FUNCTION app.protect_version_source() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF ROW(NEW.tenant_id, NEW.document_id, NEW.version_id, NEW.content_hash,
           NEW.pdf_bytes, NEW.profile_id, NEW.uploader_id, NEW.created_at)
       IS DISTINCT FROM
       ROW(OLD.tenant_id, OLD.document_id, OLD.version_id, OLD.content_hash,
           OLD.pdf_bytes, OLD.profile_id, OLD.uploader_id, OLD.created_at) THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Version source is immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER document_versions_immutable_source BEFORE UPDATE ON app.document_versions
    FOR EACH ROW EXECUTE FUNCTION app.protect_version_source();

CREATE FUNCTION app.reject_profile_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Indexing profiles are immutable';
END;
$$;
CREATE TRIGGER indexing_profiles_immutable BEFORE UPDATE ON app.indexing_profiles
    FOR EACH STATEMENT EXECUTE FUNCTION app.reject_profile_update();

-- Detailed capability/ACL policies and runtime grants ship with authorization.
-- Until then all tenant tables fail closed, even for their non-bypass owner.
ALTER TABLE app.indexing_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.indexing_profiles FORCE ROW LEVEL SECURITY;
ALTER TABLE app.documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.documents FORCE ROW LEVEL SECURITY;
ALTER TABLE app.document_acl ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.document_acl FORCE ROW LEVEL SECURITY;
ALTER TABLE app.document_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.document_versions FORCE ROW LEVEL SECURITY;
ALTER TABLE app.ingest_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.ingest_jobs FORCE ROW LEVEL SECURITY;
ALTER TABLE search.embeddings ENABLE ROW LEVEL SECURITY;
ALTER TABLE search.embeddings FORCE ROW LEVEL SECURITY;
ALTER TABLE search.chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE search.chunks FORCE ROW LEVEL SECURITY;
ALTER TABLE app.audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.audit_events FORCE ROW LEVEL SECURITY;

REVOKE ALL ON ALL TABLES IN SCHEMA app, search, reporting FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA app, search, reporting FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA app, search, reporting REVOKE ALL ON TABLES FROM PUBLIC;
-- PostgreSQL's global PUBLIC EXECUTE default cannot be removed per schema.
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
