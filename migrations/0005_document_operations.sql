-- A definer owned by a superuser would bypass forced RLS. Refuse unsafe
-- deployment instead of relying on the operator to notice a wrong login.
DO $$
BEGIN
    IF current_user <> 'hr_migrator' OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=current_user AND (rolsuper OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'Document operations require the non-bypass migration identity';
    END IF;
END;
$$;

-- Only these reviewed routines gain owner privileges. The non-bypass owner
-- remains subject to forced RLS, scoped by application-controlled local settings.
CREATE POLICY operation_acl_read ON app.document_acl FOR SELECT TO hr_migrator
USING (tenant_id=app.scope_tenant() AND subject_kind='principal'
       AND subject_id=app.scope_principal() AND revoked_at IS NULL);
-- Row-locking SELECT requires the matching UPDATE policy too. No runtime
-- UPDATE grant exists; the routines never update ACL contents.
CREATE POLICY operation_acl_lock ON app.document_acl FOR UPDATE TO hr_migrator
USING (tenant_id=app.scope_tenant() AND subject_kind='principal'
       AND subject_id=app.scope_principal() AND permission='write' AND revoked_at IS NULL)
WITH CHECK (false);
CREATE POLICY operation_acl_create ON app.document_acl FOR INSERT TO hr_migrator
WITH CHECK (tenant_id=app.scope_tenant() AND subject_kind='principal'
            AND subject_id=app.scope_principal() AND permission='write' AND revoked_at IS NULL);
CREATE POLICY operation_document_read ON app.documents FOR SELECT TO hr_migrator
USING (app.document_allowed(tenant_id,document_id,false));
CREATE POLICY operation_document_create ON app.documents FOR INSERT TO hr_migrator
WITH CHECK (tenant_id=app.scope_tenant() AND app.scope_principal() IS NOT NULL
            AND active_version_id IS NULL AND latest_requested_version_id IS NULL AND deleted_at IS NULL);
CREATE POLICY operation_document_update ON app.documents FOR UPDATE TO hr_migrator
USING (app.document_allowed(tenant_id,document_id,true))
WITH CHECK (app.document_allowed(tenant_id,document_id,true));
CREATE POLICY operation_profile_read ON app.indexing_profiles FOR SELECT TO hr_migrator
USING (tenant_id=app.scope_tenant() AND app.scope_principal() IS NOT NULL);
CREATE POLICY operation_profile_create ON app.indexing_profiles FOR INSERT TO hr_migrator
WITH CHECK (tenant_id=app.scope_tenant() AND app.scope_principal() IS NOT NULL);
CREATE POLICY operation_version_read ON app.document_versions FOR SELECT TO hr_migrator
USING (app.version_allowed(tenant_id,document_id,version_id,false,true));
CREATE POLICY operation_version_create ON app.document_versions FOR INSERT TO hr_migrator
WITH CHECK (app.version_allowed(tenant_id,document_id,version_id,false,true)
            AND uploader_id=app.scope_principal());
CREATE POLICY operation_job_read ON app.ingest_jobs FOR SELECT TO hr_migrator
USING (app.version_allowed(tenant_id,document_id,version_id,false,true));
CREATE POLICY operation_job_create ON app.ingest_jobs FOR INSERT TO hr_migrator
WITH CHECK (app.version_allowed(tenant_id,document_id,version_id,false,true)
            AND state='queued' AND attempt=0 AND lease_token IS NULL AND lease_expires_at IS NULL);

CREATE FUNCTION app.submit_pdf(target_document uuid, content bytea, model_name text,
                               vector_dimensions integer, chunk_revision text)
RETURNS TABLE(document_id uuid, version_id uuid, job_id uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    tenant uuid := app.scope_tenant();
    principal uuid := app.scope_principal();
    doc uuid := target_document;
    profile uuid;
    version uuid;
    job uuid;
BEGIN
    IF tenant IS NULL OR principal IS NULL THEN
        RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='Object not found';
    END IF;
    IF content IS NULL OR octet_length(content) NOT BETWEEN 5 AND 10485760
       OR substring(content FROM 1 FOR 5) <> decode('255044462d','hex')
       OR model_name IS NULL OR length(btrim(model_name)) NOT BETWEEN 1 AND 8192
       OR vector_dimensions IS NULL OR vector_dimensions NOT BETWEEN 1 AND 16000
       OR chunk_revision IS NULL OR length(btrim(chunk_revision)) NOT BETWEEN 1 AND 8192 THEN
        RAISE EXCEPTION USING ERRCODE='22023', MESSAGE='Invalid upload';
    END IF;
    IF doc IS NULL THEN
        doc := gen_random_uuid();
        INSERT INTO app.documents(tenant_id,document_id,title) VALUES(tenant,doc,'Uploaded PDF');
        INSERT INTO app.document_acl(tenant_id,document_id,subject_kind,subject_id,permission)
            VALUES(tenant,doc,'principal',principal,'write');
    ELSE
        -- Serialize revision/deduplication/deletion for this document. ACL rows
        -- are locked too, so a concurrent revocation has a defined ordering.
        PERFORM 1 FROM app.document_acl a WHERE a.tenant_id=tenant AND a.document_id=doc
            AND a.permission='write' FOR SHARE;
        PERFORM 1 FROM app.documents d WHERE d.tenant_id=tenant AND d.document_id=doc
            AND d.deleted_at IS NULL AND app.document_allowed(tenant,doc,true) FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='Object not found';
        END IF;
    END IF;
    INSERT INTO app.indexing_profiles(tenant_id,profile_id,model,dimensions,chunker_version)
        VALUES(tenant,gen_random_uuid(),model_name,vector_dimensions,chunk_revision)
        ON CONFLICT(tenant_id,model,dimensions,chunker_version) DO NOTHING;
    SELECT p.profile_id INTO STRICT profile FROM app.indexing_profiles p
        WHERE p.tenant_id=tenant AND p.model=model_name AND p.dimensions=vector_dimensions
        AND p.chunker_version=chunk_revision;
    SELECT v.version_id,j.job_id INTO version,job FROM app.document_versions v
        JOIN app.ingest_jobs j USING(tenant_id,document_id,version_id)
        WHERE v.tenant_id=tenant AND v.document_id=doc
        AND v.content_hash=sha256(content) AND v.profile_id=profile;
    IF FOUND THEN
        RETURN QUERY SELECT doc,version,job;
        RETURN;
    END IF;
    version := gen_random_uuid();
    job := gen_random_uuid();
    INSERT INTO app.document_versions(tenant_id,document_id,version_id,content_hash,pdf_bytes,profile_id,uploader_id)
        VALUES(tenant,doc,version,sha256(content),content,profile,principal);
    INSERT INTO app.ingest_jobs(tenant_id,job_id,document_id,version_id) VALUES(tenant,job,doc,version);
    UPDATE app.documents d SET latest_requested_version_id=version
        WHERE d.tenant_id=tenant AND d.document_id=doc;
    RETURN QUERY SELECT doc,version,job;
END;
$$;

CREATE FUNCTION app.soft_delete_document(target_document uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM 1 FROM app.document_acl a WHERE a.tenant_id=app.scope_tenant()
        AND a.document_id=target_document AND a.permission='write' FOR SHARE;
    UPDATE app.documents d SET deleted_at=clock_timestamp()
        WHERE d.tenant_id=app.scope_tenant() AND d.document_id=target_document
        AND d.deleted_at IS NULL AND app.document_allowed(d.tenant_id,d.document_id,true);
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='Object not found';
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION app.submit_pdf(uuid,bytea,text,integer,text), app.soft_delete_document(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.submit_pdf(uuid,bytea,text,integer,text), app.soft_delete_document(uuid) TO hr_app;

-- Expose a count only: application sessions must never gain staged text/vector reads.
CREATE POLICY operation_chunk_count ON search.chunks FOR SELECT TO hr_migrator
USING (app.version_allowed(tenant_id,document_id,version_id,false,false));
CREATE FUNCTION app.indexed_chunk_count(target_document uuid, target_version uuid) RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT count(*) FROM search.chunks c WHERE c.tenant_id=app.scope_tenant()
        AND c.document_id=target_document AND c.version_id=target_version
        AND EXISTS (SELECT 1 FROM app.documents d WHERE d.tenant_id=c.tenant_id
                    AND d.document_id=c.document_id AND d.deleted_at IS NULL);
$$;
REVOKE ALL ON FUNCTION app.indexed_chunk_count(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.indexed_chunk_count(uuid,uuid) TO hr_app;
