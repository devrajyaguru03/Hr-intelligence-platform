-- Retention is an ingestion capability, never a runtime table-write grant.
DO $$ BEGIN
    IF current_user <> 'hr_migrator' OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=current_user AND (rolsuper OR rolbypassrls)
    ) THEN RAISE EXCEPTION 'Retention requires the non-bypass migration identity'; END IF;
END $$;

ALTER TABLE app.document_versions ADD COLUMN retired_at timestamptz;
ALTER TABLE search.embeddings ADD COLUMN created_at timestamptz NOT NULL DEFAULT clock_timestamp();
CREATE INDEX versions_retired ON app.document_versions(retired_at) WHERE retired_at IS NOT NULL;
CREATE INDEX documents_deleted ON app.documents(deleted_at) WHERE deleted_at IS NOT NULL;
CREATE INDEX embeddings_created ON search.embeddings(created_at);

-- Only the non-bypass routine owner receives these policies. Runtime logins
-- cannot write tables even if they manufacture the transaction-local marker.
CREATE POLICY retention_versions_update ON app.document_versions FOR UPDATE TO hr_migrator
USING (current_setting('app.retention',true)='on')
WITH CHECK (current_setting('app.retention',true)='on');
CREATE POLICY retention_documents_update ON app.documents FOR UPDATE TO hr_migrator
USING (current_setting('app.retention',true)='on')
WITH CHECK (current_setting('app.retention',true)='on');
CREATE POLICY retention_versions_delete ON app.document_versions FOR DELETE TO hr_migrator
USING (current_setting('app.retention',true)='on');
CREATE POLICY retention_jobs_delete ON app.ingest_jobs FOR DELETE TO hr_migrator
USING (current_setting('app.retention',true)='on');
CREATE POLICY retention_chunks ON search.chunks FOR ALL TO hr_migrator
USING (current_setting('app.retention',true)='on')
WITH CHECK (false);
CREATE POLICY retention_embeddings ON search.embeddings FOR ALL TO hr_migrator
USING (current_setting('app.retention',true)='on')
WITH CHECK (false);

CREATE FUNCTION app.retire_unreferenced_versions() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE previous text := current_setting('app.retention',true);
BEGIN
    PERFORM set_config('app.retention','on',true);
    -- The pointer update already holds the document lock. Start retention when
    -- a version loses both protected pointers, not when its upload started.
    UPDATE app.document_versions v SET retired_at=clock_timestamp()
      WHERE v.tenant_id=NEW.tenant_id AND v.document_id=NEW.document_id
        AND v.retired_at IS NULL
        AND v.version_id IS DISTINCT FROM NEW.active_version_id
        AND v.version_id IS DISTINCT FROM NEW.latest_requested_version_id;
    PERFORM set_config('app.retention',coalesce(previous,''),true);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION app.retire_unreferenced_versions() FROM PUBLIC;
CREATE TRIGGER documents_retire_versions AFTER UPDATE OF active_version_id,latest_requested_version_id
ON app.documents FOR EACH ROW EXECUTE FUNCTION app.retire_unreferenced_versions();

-- Existing obsolete versions receive a full retention interval after deployment.
SELECT set_config('app.retention','on',true);
UPDATE app.document_versions v SET retired_at=clock_timestamp()
FROM app.documents d WHERE d.tenant_id=v.tenant_id AND d.document_id=v.document_id
    AND v.version_id IS DISTINCT FROM d.active_version_id
    AND v.version_id IS DISTINCT FROM d.latest_requested_version_id;
SELECT set_config('app.retention','',true);

-- Definer reads must validate authorization explicitly, even if a caller sets
-- a maintenance marker before invoking them. Never treat a custom GUC as identity.
CREATE OR REPLACE FUNCTION app.indexed_chunk_count(target_document uuid, target_version uuid) RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT count(*) FROM search.chunks c WHERE c.tenant_id=app.scope_tenant()
        AND c.document_id=target_document AND c.version_id=target_version
        AND app.document_allowed(c.tenant_id,c.document_id,false)
        AND EXISTS (SELECT 1 FROM app.documents d WHERE d.tenant_id=c.tenant_id
                    AND d.document_id=c.document_id AND d.deleted_at IS NULL);
$$;

CREATE FUNCTION app.purge_retained(retention_days integer, batch_size integer)
RETURNS TABLE(versions integer, embeddings integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE candidate record; orphan record; cutoff timestamptz;
    previous text := current_setting('app.retention',true);
    old_tenant text := current_setting('app.tenant_id',true);
    old_principal text := current_setting('app.principal_id',true);
    locked_jobs integer; total_jobs integer; removed integer;
BEGIN
    IF retention_days IS NULL OR retention_days NOT BETWEEN 1 AND 36500
       OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='Invalid retention configuration'; END IF;
    cutoff := statement_timestamp()-make_interval(days=>retention_days);
    versions := 0; embeddings := 0;
    PERFORM set_config('app.retention','on',true);
    -- Skip busy documents. Taking job locks without waiting avoids inversion
    -- with ingestion's job-then-document lock order.
    FOR candidate IN
        SELECT v.tenant_id,v.document_id,v.version_id,v.uploader_id
        FROM app.document_versions v JOIN app.documents d USING(tenant_id,document_id)
        WHERE d.deleted_at<=cutoff OR (d.deleted_at IS NULL AND v.retired_at<=cutoff
          AND v.version_id IS DISTINCT FROM d.active_version_id
          AND v.version_id IS DISTINCT FROM d.latest_requested_version_id)
        ORDER BY coalesce(d.deleted_at,v.retired_at),v.tenant_id,v.version_id
        LIMIT batch_size FOR UPDATE OF d SKIP LOCKED
    LOOP
        -- Refresh after acquiring the document lock: another cleaner may have
        -- removed this version after the candidate scan's snapshot was taken.
        PERFORM 1 FROM app.document_versions v JOIN app.documents d USING(tenant_id,document_id)
          WHERE v.tenant_id=candidate.tenant_id AND v.version_id=candidate.version_id
            AND (d.deleted_at<=cutoff OR (d.deleted_at IS NULL AND v.retired_at<=cutoff
              AND v.version_id IS DISTINCT FROM d.active_version_id
              AND v.version_id IS DISTINCT FROM d.latest_requested_version_id));
        IF NOT FOUND THEN CONTINUE; END IF;
        SELECT count(*) INTO total_jobs FROM app.ingest_jobs j
          WHERE j.tenant_id=candidate.tenant_id AND j.version_id=candidate.version_id;
        SELECT count(*) INTO locked_jobs FROM (
          SELECT j.job_id FROM app.ingest_jobs j WHERE j.tenant_id=candidate.tenant_id
            AND j.version_id=candidate.version_id FOR UPDATE SKIP LOCKED) locked;
        IF locked_jobs<>total_jobs THEN CONTINUE; END IF;
        PERFORM set_config('app.tenant_id',candidate.tenant_id::text,true);
        PERFORM set_config('app.principal_id','00000000-0000-0000-0000-000000000090',true);
        -- Keep a document tombstone and append-only audits. Drop only pointers
        -- into expired deleted content; live pointers are never cleared.
        UPDATE app.documents d SET
          active_version_id=CASE WHEN d.active_version_id=candidate.version_id THEN NULL ELSE d.active_version_id END,
          latest_requested_version_id=CASE WHEN d.latest_requested_version_id=candidate.version_id THEN NULL ELSE d.latest_requested_version_id END
        WHERE d.tenant_id=candidate.tenant_id AND d.document_id=candidate.document_id
          AND d.deleted_at<=cutoff;
        DELETE FROM search.chunks c WHERE c.tenant_id=candidate.tenant_id AND c.version_id=candidate.version_id;
        DELETE FROM app.ingest_jobs j WHERE j.tenant_id=candidate.tenant_id AND j.version_id=candidate.version_id;
        DELETE FROM app.document_versions v WHERE v.tenant_id=candidate.tenant_id AND v.version_id=candidate.version_id;
        versions := versions+1;
        INSERT INTO app.audit_events(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms,evidence_ids)
          VALUES(candidate.tenant_id,gen_random_uuid(),gen_random_uuid(),app.scope_principal(),
                 'delete','allowed',0,ARRAY[candidate.version_id]);
    END LOOP;
    -- Full owner visibility is essential here: a revoked or foreign document
    -- reference must still protect its embedding. Foreign keys also fence
    -- concurrent references; a racing insert keeps the entry for a later pass.
    FOR orphan IN SELECT e.tenant_id,e.embedding_id FROM search.embeddings e
        WHERE e.created_at<=cutoff AND NOT EXISTS (SELECT 1 FROM search.chunks c
          WHERE c.tenant_id=e.tenant_id AND c.embedding_id=e.embedding_id)
        ORDER BY e.created_at,e.tenant_id,e.embedding_id
        LIMIT batch_size FOR UPDATE OF e SKIP LOCKED
    LOOP
        removed := 0;
        BEGIN
            DELETE FROM search.embeddings e WHERE e.tenant_id=orphan.tenant_id AND e.embedding_id=orphan.embedding_id
              AND NOT EXISTS (SELECT 1 FROM search.chunks c WHERE c.tenant_id=e.tenant_id AND c.embedding_id=e.embedding_id);
            GET DIAGNOSTICS removed=ROW_COUNT;
        EXCEPTION WHEN foreign_key_violation THEN removed := 0; -- A concurrent reference won.
        END;
        embeddings := embeddings+removed;
        IF removed>0 THEN
            PERFORM set_config('app.tenant_id',orphan.tenant_id::text,true);
            PERFORM set_config('app.principal_id','00000000-0000-0000-0000-000000000090',true);
            INSERT INTO app.audit_events(tenant_id,event_id,run_id,actor_ref,action,outcome,latency_ms,evidence_ids)
              VALUES(orphan.tenant_id,gen_random_uuid(),gen_random_uuid(),app.scope_principal(),
                     'delete','allowed',0,ARRAY[orphan.embedding_id]);
        END IF;
    END LOOP;
    PERFORM set_config('app.retention',coalesce(previous,''),true);
    PERFORM set_config('app.tenant_id',coalesce(old_tenant,''),true);
    PERFORM set_config('app.principal_id',coalesce(old_principal,''),true);
    RETURN NEXT;
END $$;
REVOKE ALL ON FUNCTION app.purge_retained(integer,integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.purge_retained(integer,integer) TO hr_ingest;
