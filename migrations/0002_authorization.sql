-- Roles are provisioned by the DBA, not by a runtime or migration connection.
-- All helpers are SECURITY INVOKER: none bypasses forced RLS or owns extra rights.
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA app, search, reporting FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA app, search, reporting FROM PUBLIC;
REVOKE ALL ON SCHEMA app, search, reporting FROM hr_app, hr_ingest, hr_retrieval, hr_reporting;
REVOKE ALL ON ALL TABLES IN SCHEMA app, search, reporting
    FROM hr_app, hr_ingest, hr_retrieval, hr_reporting;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA app, search, reporting
    FROM hr_app, hr_ingest, hr_retrieval, hr_reporting;
GRANT USAGE ON SCHEMA app TO hr_app, hr_ingest, hr_retrieval, hr_reporting;
GRANT USAGE ON SCHEMA search TO hr_ingest, hr_retrieval;
GRANT USAGE ON SCHEMA reporting TO hr_reporting;

CREATE FUNCTION app.scope_tenant() RETURNS uuid
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RETURN nullif(current_setting('app.tenant_id', true), '')::uuid;
EXCEPTION WHEN invalid_text_representation THEN RETURN NULL;
END;
$$;
CREATE FUNCTION app.scope_principal() RETURNS uuid
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RETURN nullif(current_setting('app.principal_id', true), '')::uuid;
EXCEPTION WHEN invalid_text_representation THEN RETURN NULL;
END;
$$;

-- ACL reads terminate here; they never recurse into the document policy.
GRANT SELECT ON app.document_acl TO hr_app, hr_ingest, hr_retrieval;
CREATE POLICY acl_self ON app.document_acl FOR SELECT TO hr_app, hr_ingest, hr_retrieval
USING (tenant_id = app.scope_tenant() AND subject_kind = 'principal'
       AND subject_id = app.scope_principal() AND revoked_at IS NULL);

CREATE FUNCTION app.document_allowed(target_tenant uuid, target_document uuid, needs_write boolean)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, pg_temp AS $$
    SELECT target_tenant = app.scope_tenant() AND app.scope_principal() IS NOT NULL
        AND EXISTS (SELECT 1 FROM app.document_acl a
                    WHERE a.tenant_id = target_tenant AND a.document_id = target_document
                    AND (NOT needs_write OR a.permission = 'write'));
$$;

GRANT SELECT ON app.documents TO hr_app, hr_ingest, hr_retrieval;
CREATE POLICY documents_read ON app.documents FOR SELECT TO hr_app, hr_retrieval
USING (deleted_at IS NULL AND app.document_allowed(tenant_id, document_id, false));
CREATE POLICY documents_ingest_read ON app.documents FOR SELECT TO hr_ingest
USING (deleted_at IS NULL AND app.document_allowed(tenant_id, document_id, true));

-- Creation, ACL administration, deletion and publication need atomic use-case
-- routines in their vertical slices. No direct grant can bootstrap its own ACL,
-- resurrect a document, change an active pointer or manufacture a worker lease.
CREATE FUNCTION app.version_allowed(target_tenant uuid, target_document uuid, target_version uuid,
                                    active_only boolean, needs_write boolean)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (SELECT 1 FROM app.documents d
                   WHERE d.tenant_id = target_tenant AND d.document_id = target_document
                   AND (NOT active_only OR d.active_version_id = target_version)
                   AND app.document_allowed(target_tenant, target_document, needs_write));
$$;

GRANT SELECT (tenant_id, document_id, version_id, content_hash, profile_id, uploader_id,
              created_at, page_count, extracted_pages, expected_chunk_count)
    ON app.document_versions TO hr_app;
GRANT SELECT ON app.document_versions TO hr_ingest;
GRANT SELECT ON app.ingest_jobs TO hr_app, hr_ingest;
CREATE POLICY versions_app_read ON app.document_versions FOR SELECT TO hr_app
USING (app.version_allowed(tenant_id, document_id, version_id, false, false));
CREATE POLICY versions_ingest_read ON app.document_versions FOR SELECT TO hr_ingest
USING (app.version_allowed(tenant_id, document_id, version_id, false, true));
CREATE POLICY jobs_app_read ON app.ingest_jobs FOR SELECT TO hr_app
USING (app.version_allowed(tenant_id, document_id, version_id, false, false));
CREATE POLICY jobs_ingest_read ON app.ingest_jobs FOR SELECT TO hr_ingest
USING (app.version_allowed(tenant_id, document_id, version_id, false, true));

GRANT SELECT ON search.chunks, search.embeddings TO hr_ingest, hr_retrieval;
CREATE POLICY chunks_retrieval_read ON search.chunks FOR SELECT TO hr_retrieval
USING (app.version_allowed(tenant_id, document_id, version_id, true, false));
CREATE POLICY chunks_ingest_read ON search.chunks FOR SELECT TO hr_ingest
USING (app.version_allowed(tenant_id, document_id, version_id, false, true));
-- A tenant-scoped cache entry is visible only through an authorized owning chunk.
CREATE POLICY embeddings_read ON search.embeddings FOR SELECT TO hr_ingest, hr_retrieval
USING (tenant_id = app.scope_tenant() AND EXISTS (
    SELECT 1 FROM search.chunks c WHERE c.tenant_id = embeddings.tenant_id
      AND c.profile_id = embeddings.profile_id AND c.embedding_id = embeddings.embedding_id));

GRANT SELECT ON app.indexing_profiles TO hr_app, hr_ingest, hr_retrieval;
CREATE POLICY profiles_app_read ON app.indexing_profiles FOR SELECT TO hr_app, hr_ingest
USING (tenant_id = app.scope_tenant() AND EXISTS (
    SELECT 1 FROM app.document_versions v WHERE v.tenant_id = indexing_profiles.tenant_id
      AND v.profile_id = indexing_profiles.profile_id));
CREATE POLICY profiles_retrieval_read ON app.indexing_profiles FOR SELECT TO hr_retrieval
USING (tenant_id = app.scope_tenant() AND EXISTS (
    SELECT 1 FROM search.chunks c WHERE c.tenant_id = indexing_profiles.tenant_id
      AND c.profile_id = indexing_profiles.profile_id));

-- Append-only, structured audit writes; runtime identities never read the ledger.
GRANT INSERT ON app.audit_events TO hr_app, hr_ingest, hr_retrieval, hr_reporting;
CREATE POLICY audit_append ON app.audit_events FOR INSERT
TO hr_app, hr_ingest, hr_retrieval, hr_reporting
WITH CHECK (tenant_id = app.scope_tenant() AND actor_ref = app.scope_principal());

GRANT EXECUTE ON FUNCTION app.scope_tenant(), app.scope_principal()
    TO hr_app, hr_ingest, hr_retrieval, hr_reporting;
GRANT EXECUTE ON FUNCTION app.document_allowed(uuid, uuid, boolean),
    app.version_allowed(uuid, uuid, uuid, boolean, boolean) TO hr_app, hr_ingest, hr_retrieval;

-- No reporting tables/views exist yet. Only explicitly reviewed views will be
-- granted SELECT, with forced RLS on their sources and non-bypass view ownership.
-- Future tables/functions must continue to start private.
ALTER DEFAULT PRIVILEGES IN SCHEMA app, search, reporting REVOKE ALL ON TABLES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
