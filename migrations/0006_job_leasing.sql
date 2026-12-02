-- All definer routines must remain owned by the non-bypass deployment identity.
DO $$ BEGIN
    IF current_user <> 'hr_migrator' OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=current_user AND (rolsuper OR rolbypassrls)
    ) THEN RAISE EXCEPTION 'Job operations require the non-bypass migration identity'; END IF;
END $$;

-- These predicates must be self-contained: queue discovery needs owner-only
-- cross-tenant SELECT policies and cannot rely on ACL SELECT filtering.
CREATE OR REPLACE FUNCTION app.document_allowed(target_tenant uuid, target_document uuid, needs_write boolean)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog AS $$
    SELECT target_tenant=app.scope_tenant() AND app.scope_principal() IS NOT NULL
      AND EXISTS (SELECT 1 FROM app.document_acl a WHERE a.tenant_id=target_tenant
        AND a.document_id=target_document AND a.subject_kind='principal'
        AND a.subject_id=app.scope_principal() AND a.revoked_at IS NULL
        AND (NOT needs_write OR a.permission='write'));
$$;
CREATE OR REPLACE FUNCTION app.version_allowed(target_tenant uuid, target_document uuid, target_version uuid,
                                               active_only boolean, needs_write boolean)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog AS $$
    SELECT EXISTS (SELECT 1 FROM app.documents d WHERE d.tenant_id=target_tenant
      AND d.document_id=target_document AND d.deleted_at IS NULL
      AND (NOT active_only OR d.active_version_id=target_version)
      AND app.document_allowed(target_tenant,target_document,needs_write));
$$;
CREATE POLICY queue_owner_acl ON app.document_acl FOR SELECT TO hr_migrator USING (true);
CREATE POLICY queue_owner_documents ON app.documents FOR SELECT TO hr_migrator USING (true);
CREATE POLICY queue_owner_versions ON app.document_versions FOR SELECT TO hr_migrator USING (true);
CREATE POLICY queue_owner_jobs_read ON app.ingest_jobs FOR SELECT TO hr_migrator USING (true);
CREATE POLICY queue_owner_jobs_write ON app.ingest_jobs FOR UPDATE TO hr_migrator USING (true) WITH CHECK (true);

CREATE FUNCTION app.lease_allows(target_tenant uuid, target_document uuid, target_version uuid)
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE token uuid;
BEGIN
    BEGIN token := nullif(current_setting('app.lease_token',true),'')::uuid;
    EXCEPTION WHEN invalid_text_representation THEN RETURN false; END;
    RETURN target_tenant=app.scope_tenant() AND EXISTS (
      SELECT 1 FROM app.ingest_jobs j JOIN app.document_versions v USING(tenant_id,document_id,version_id)
      JOIN app.documents d USING(tenant_id,document_id)
      WHERE j.tenant_id=target_tenant AND j.document_id=target_document
        AND (target_version IS NULL OR j.version_id=target_version)
        AND j.state='running' AND j.lease_token=token AND j.lease_expires_at>clock_timestamp()
        AND v.uploader_id=app.scope_principal() AND d.deleted_at IS NULL
        AND d.latest_requested_version_id=j.version_id
        AND app.document_allowed(j.tenant_id,j.document_id,true));
END $$;
REVOKE ALL ON FUNCTION app.lease_allows(uuid,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.lease_allows(uuid,uuid,uuid) TO hr_ingest;

DROP POLICY documents_ingest_read ON app.documents;
DROP POLICY versions_ingest_read ON app.document_versions;
DROP POLICY jobs_ingest_read ON app.ingest_jobs;
DROP POLICY chunks_ingest_read ON search.chunks;
CREATE POLICY documents_ingest_read ON app.documents FOR SELECT TO hr_ingest
USING (app.lease_allows(tenant_id,document_id,NULL));
CREATE POLICY versions_ingest_read ON app.document_versions FOR SELECT TO hr_ingest
USING (app.lease_allows(tenant_id,document_id,version_id));
CREATE POLICY jobs_ingest_read ON app.ingest_jobs FOR SELECT TO hr_ingest
USING (app.lease_allows(tenant_id,document_id,version_id));
CREATE POLICY chunks_ingest_read ON search.chunks FOR SELECT TO hr_ingest
USING (app.lease_allows(tenant_id,document_id,version_id));
-- Knowing tenant/principal must not allow a second worker to steal the token.
REVOKE SELECT ON app.ingest_jobs FROM hr_ingest;
REVOKE SELECT ON app.ingest_jobs FROM hr_app;
GRANT SELECT (tenant_id,job_id,document_id,version_id,state,attempt,next_attempt_at,failure_code,created_at)
ON app.ingest_jobs TO hr_app;
GRANT SELECT (tenant_id,job_id,document_id,version_id,state,attempt,next_attempt_at,failure_code,created_at)
ON app.ingest_jobs TO hr_ingest;

CREATE POLICY worker_version_update ON app.document_versions FOR UPDATE TO hr_migrator
USING (app.lease_allows(tenant_id,document_id,version_id))
WITH CHECK (app.lease_allows(tenant_id,document_id,version_id));
CREATE POLICY worker_chunks ON search.chunks FOR ALL TO hr_migrator
USING (app.lease_allows(tenant_id,document_id,version_id))
WITH CHECK (app.lease_allows(tenant_id,document_id,version_id));
CREATE POLICY worker_embeddings ON search.embeddings FOR ALL TO hr_migrator
USING (tenant_id=app.scope_tenant()) WITH CHECK (tenant_id=app.scope_tenant());
CREATE POLICY worker_profile_read ON app.indexing_profiles FOR SELECT TO hr_migrator
USING (tenant_id=app.scope_tenant());
CREATE POLICY worker_audit ON app.audit_events FOR INSERT TO hr_migrator
WITH CHECK (tenant_id=app.scope_tenant() AND actor_ref=app.scope_principal());

-- Private helper. Lock before checking wall-clock expiry, then lock ACL/document
-- so revocation, deletion and replacement serialize with every worker mutation.
CREATE FUNCTION app.lock_lease(target_job uuid, token uuid) RETURNS app.ingest_jobs
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs; principal uuid;
BEGIN
    SELECT * INTO job FROM app.ingest_jobs j WHERE j.tenant_id=app.scope_tenant()
        AND j.job_id=target_job FOR UPDATE;
    IF NOT FOUND OR job.state<>'running' OR token IS NULL OR job.lease_token<>token THEN
        RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
    SELECT v.uploader_id INTO principal FROM app.document_versions v
        WHERE v.tenant_id=job.tenant_id AND v.version_id=job.version_id;
    PERFORM 1 FROM app.document_acl a WHERE a.tenant_id=job.tenant_id
        AND a.document_id=job.document_id AND a.subject_kind='principal'
        AND a.subject_id=principal AND a.permission='write' AND a.revoked_at IS NULL FOR SHARE;
    IF NOT FOUND OR principal IS DISTINCT FROM app.scope_principal() THEN
        RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
    PERFORM 1 FROM app.documents d WHERE d.tenant_id=job.tenant_id AND d.document_id=job.document_id
        AND d.deleted_at IS NULL AND d.latest_requested_version_id=job.version_id FOR UPDATE;
    IF NOT FOUND OR job.lease_expires_at<=clock_timestamp() THEN
        RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
    PERFORM set_config('app.lease_token',token::text,true);
    RETURN job;
END $$;
REVOKE ALL ON FUNCTION app.lock_lease(uuid,uuid) FROM PUBLIC;

CREATE FUNCTION app.claim_job()
RETURNS TABLE(tenant_id uuid,principal_id uuid,document_id uuid,version_id uuid,job_id uuid,
              lease_token uuid,lease_expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs; principal uuid; eligible boolean; scanned integer;
BEGIN
    -- Bounded cleanup avoids an unbounded transaction on a large dead queue.
    FOR scanned IN 1..32 LOOP
        SELECT j.* INTO job FROM app.ingest_jobs j
          WHERE (j.state IN ('queued','retry') AND j.next_attempt_at<=clock_timestamp())
             OR (j.state='running' AND j.lease_expires_at<=clock_timestamp())
          ORDER BY j.next_attempt_at,j.created_at,j.job_id FOR UPDATE SKIP LOCKED LIMIT 1;
        IF NOT FOUND THEN RETURN; END IF;
        SELECT v.uploader_id INTO principal FROM app.document_versions v
            WHERE v.tenant_id=job.tenant_id AND v.version_id=job.version_id;
        PERFORM set_config('app.tenant_id',job.tenant_id::text,true);
        PERFORM set_config('app.principal_id',principal::text,true);
        PERFORM 1 FROM app.document_acl a WHERE a.tenant_id=job.tenant_id
          AND a.document_id=job.document_id AND a.subject_kind='principal' AND a.subject_id=principal
          AND a.permission='write' AND a.revoked_at IS NULL FOR SHARE;
        eligible := FOUND;
        PERFORM 1 FROM app.documents d WHERE d.tenant_id=job.tenant_id AND d.document_id=job.document_id
          AND d.deleted_at IS NULL AND d.latest_requested_version_id=job.version_id FOR UPDATE;
        eligible := eligible AND FOUND;
        IF NOT eligible THEN
            UPDATE app.ingest_jobs j SET state='superseded',lease_token=NULL,lease_expires_at=NULL,failure_code=NULL
                WHERE j.tenant_id=job.tenant_id AND j.job_id=job.job_id;
        ELSIF job.attempt>=5 OR job.state='running' THEN
            UPDATE app.ingest_jobs j SET state=CASE WHEN job.attempt>=5 THEN 'failed' ELSE 'retry' END,
                lease_token=NULL,lease_expires_at=NULL,failure_code='unavailable',
                next_attempt_at=clock_timestamp()+make_interval(secs=>least(300,5*power(2,least(job.attempt,6))::integer))
                WHERE j.tenant_id=job.tenant_id AND j.job_id=job.job_id;
        ELSE
            UPDATE app.ingest_jobs j SET state='running',attempt=j.attempt+1,
                lease_token=gen_random_uuid(),lease_expires_at=clock_timestamp()+interval '60 seconds',failure_code=NULL
                WHERE j.tenant_id=job.tenant_id AND j.job_id=job.job_id RETURNING j.* INTO job;
            INSERT INTO app.audit_events(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms,evidence_ids)
                VALUES(job.tenant_id,gen_random_uuid(),job.job_id,principal,'access','allowed',0,ARRAY[job.version_id]);
            RETURN QUERY SELECT job.tenant_id,principal,job.document_id,job.version_id,job.job_id,
                                job.lease_token,job.lease_expires_at;
            RETURN;
        END IF;
    END LOOP;
END $$;

CREATE FUNCTION app.renew_job(target_job uuid, token uuid) RETURNS timestamptz
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs; expiry timestamptz;
BEGIN
    job := app.lock_lease(target_job,token);
    UPDATE app.ingest_jobs j SET lease_expires_at=clock_timestamp()+interval '60 seconds'
        WHERE j.tenant_id=job.tenant_id AND j.job_id=job.job_id AND j.lease_expires_at>clock_timestamp()
        RETURNING j.lease_expires_at INTO expiry;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
    RETURN expiry;
END $$;

CREATE FUNCTION app.stage_job(target_job uuid, token uuid, chunks jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs; profile uuid; dimensions integer; chunk record; embedding uuid;
BEGIN
    job := app.lock_lease(target_job,token);
    IF chunks IS NULL OR jsonb_typeof(chunks)<>'array' OR jsonb_array_length(chunks) NOT BETWEEN 1 AND 128
        OR pg_column_size(chunks)>16777216 THEN
        RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='Invalid chunk batch'; END IF;
    SELECT v.profile_id,p.dimensions INTO STRICT profile,dimensions FROM app.document_versions v
        JOIN app.indexing_profiles p USING(tenant_id,profile_id)
        WHERE v.tenant_id=job.tenant_id AND v.version_id=job.version_id;
    FOR chunk IN SELECT * FROM jsonb_to_recordset(chunks) AS c(page integer,ordinal integer,text text,embedding jsonb) LOOP
        IF chunk.page IS NULL OR chunk.page<1 OR chunk.ordinal IS NULL OR chunk.ordinal<0
            OR chunk.text IS NULL OR length(btrim(chunk.text)) NOT BETWEEN 1 AND 8192
            OR jsonb_typeof(chunk.embedding) IS DISTINCT FROM 'array'
            OR jsonb_array_length(chunk.embedding)<>dimensions
            OR EXISTS (SELECT 1 FROM jsonb_array_elements(chunk.embedding) e WHERE jsonb_typeof(e)<>'number') THEN
            RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='Invalid chunk'; END IF;
        INSERT INTO search.embeddings(tenant_id,embedding_id,profile_id,dimensions,text_hash,embedding)
            VALUES(job.tenant_id,gen_random_uuid(),profile,dimensions,sha256(convert_to(chunk.text,'UTF8')),
                   chunk.embedding::text::public.vector)
            ON CONFLICT(tenant_id,text_hash,profile_id) DO NOTHING;
        SELECT e.embedding_id INTO STRICT embedding FROM search.embeddings e WHERE e.tenant_id=job.tenant_id
            AND e.profile_id=profile AND e.text_hash=sha256(convert_to(chunk.text,'UTF8'));
        INSERT INTO search.chunks(tenant_id,document_id,version_id,chunk_id,profile_id,page,ordinal,text,embedding_id)
            VALUES(job.tenant_id,job.document_id,job.version_id,gen_random_uuid(),profile,
                   chunk.page,chunk.ordinal,chunk.text,embedding)
            ON CONFLICT(tenant_id,document_id,version_id,page,ordinal)
            DO UPDATE SET text=excluded.text,embedding_id=excluded.embedding_id;
    END LOOP;
    IF NOT app.lease_allows(job.tenant_id,job.document_id,job.version_id) THEN
        RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
END $$;

CREATE FUNCTION app.publish_job(target_job uuid, token uuid, expected integer) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs;
BEGIN
    job := app.lock_lease(target_job,token);
    IF expected IS NULL OR expected<1 OR expected<>(SELECT count(*) FROM search.chunks c
        WHERE c.tenant_id=job.tenant_id AND c.version_id=job.version_id) THEN
        RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='Incomplete index'; END IF;
    UPDATE app.document_versions v SET expected_chunk_count=expected
        WHERE v.tenant_id=job.tenant_id AND v.version_id=job.version_id;
    UPDATE app.documents d SET active_version_id=job.version_id
        WHERE d.tenant_id=job.tenant_id AND d.document_id=job.document_id;
    IF NOT app.lease_allows(job.tenant_id,job.document_id,job.version_id) THEN
        RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
    UPDATE app.ingest_jobs j SET state='complete',lease_token=NULL,lease_expires_at=NULL,failure_code=NULL
        WHERE j.tenant_id=job.tenant_id AND j.job_id=job.job_id AND j.lease_expires_at>clock_timestamp();
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
END $$;

CREATE FUNCTION app.fail_job(target_job uuid, token uuid, reason text, retryable boolean) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs;
BEGIN
    job := app.lock_lease(target_job,token);
    IF reason IS NULL OR reason NOT IN ('encrypted','image_only','invalid_pdf','limit_exceeded','unavailable')
        OR retryable IS NULL THEN RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='Invalid failure'; END IF;
    UPDATE app.ingest_jobs j SET state=CASE WHEN retryable AND job.attempt<5 THEN 'retry' ELSE 'failed' END,
        failure_code=reason,lease_token=NULL,lease_expires_at=NULL,
        next_attempt_at=clock_timestamp()+make_interval(secs=>least(300,5*power(2,least(job.attempt,6))::integer))
        WHERE j.tenant_id=job.tenant_id AND j.job_id=job.job_id AND j.lease_expires_at>clock_timestamp();
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
END $$;
REVOKE ALL ON FUNCTION app.claim_job(), app.renew_job(uuid,uuid), app.stage_job(uuid,uuid,jsonb),
    app.publish_job(uuid,uuid,integer), app.fail_job(uuid,uuid,text,boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.claim_job(), app.renew_job(uuid,uuid), app.stage_job(uuid,uuid,jsonb),
    app.publish_job(uuid,uuid,integer), app.fail_job(uuid,uuid,text,boolean) TO hr_ingest;
