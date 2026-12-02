-- Reads take the same authorization locks as writes. Every routine stays owned
-- by the non-bypass migration identity; runtime table-write grants stay closed.
DO $$ BEGIN
    IF current_user <> 'hr_migrator' OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=current_user AND (rolsuper OR rolbypassrls)
    ) THEN RAISE EXCEPTION 'Ingestion operations require the non-bypass migration identity'; END IF;
END $$;

CREATE FUNCTION app.ingestion_source(target_job uuid, token uuid)
RETURNS TABLE(pdf bytea, model text, dimensions integer, chunker_version text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs;
BEGIN
    job := app.lock_lease(target_job,token);
    RETURN QUERY SELECT v.pdf_bytes,p.model,p.dimensions,p.chunker_version
      FROM app.document_versions v JOIN app.indexing_profiles p USING(tenant_id,profile_id)
      WHERE v.tenant_id=job.tenant_id AND v.version_id=job.version_id;
END $$;

CREATE FUNCTION app.ingestion_cache(target_job uuid, token uuid, hashes jsonb)
RETURNS TABLE(text_hash text, embedding jsonb)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs; profile uuid;
BEGIN
    job := app.lock_lease(target_job,token);
    IF hashes IS NULL OR jsonb_typeof(hashes)<>'array' OR jsonb_array_length(hashes) NOT BETWEEN 1 AND 128
       OR pg_column_size(hashes)>16384 THEN
        RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='Invalid cache keys'; END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements(hashes) h
       WHERE jsonb_typeof(h)<>'string' OR (h #>> '{}') !~ '^[0-9a-f]{64}$') THEN
        RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='Invalid cache keys'; END IF;
    SELECT v.profile_id INTO STRICT profile FROM app.document_versions v
       WHERE v.tenant_id=job.tenant_id AND v.version_id=job.version_id;
    RETURN QUERY SELECT encode(e.text_hash,'hex'),e.embedding::text::jsonb
       FROM search.embeddings e WHERE e.tenant_id=job.tenant_id AND e.profile_id=profile
       AND e.text_hash IN (SELECT decode(h,'hex') FROM jsonb_array_elements_text(hashes) h);
END $$;

CREATE FUNCTION app.ingestion_coverage(target_job uuid, token uuid, total integer, pages integer[])
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE job app.ingest_jobs;
BEGIN
    job := app.lock_lease(target_job,token);
    IF total IS NOT NULL AND total NOT BETWEEN 1 AND 1000 OR pages IS NULL
       OR cardinality(pages)>1000 OR array_position(pages,NULL) IS NOT NULL
       OR cardinality(pages)>0 AND (total IS NULL OR NOT (1<=ALL(pages) AND total>=ALL(pages)))
       OR pages IS DISTINCT FROM ARRAY(SELECT DISTINCT p FROM unnest(pages) p ORDER BY p) THEN
        RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='Invalid page coverage'; END IF;
    UPDATE app.document_versions v SET page_count=total,extracted_pages=pages
       WHERE v.tenant_id=job.tenant_id AND v.version_id=job.version_id;
    IF NOT app.lease_allows(job.tenant_id,job.document_id,job.version_id) THEN
        RAISE EXCEPTION USING ERRCODE='P0002',MESSAGE='Lease lost'; END IF;
END $$;

REVOKE ALL ON FUNCTION app.ingestion_source(uuid,uuid),app.ingestion_cache(uuid,uuid,jsonb),
    app.ingestion_coverage(uuid,uuid,integer,integer[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.ingestion_source(uuid,uuid),app.ingestion_cache(uuid,uuid,jsonb),
    app.ingestion_coverage(uuid,uuid,integer,integer[]) TO hr_ingest;
