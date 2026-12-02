-- Expose only a boolean compatibility check, never the private revision ledger.
-- This routine reads deployment metadata only; it cannot read tenant tables.
CREATE FUNCTION app.schema_is_current(expected integer) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT expected > 0 AND count(*) = expected AND max(revision) = expected
    FROM migration_control.schema_revisions;
$$;
REVOKE ALL ON FUNCTION app.schema_is_current(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.schema_is_current(integer)
    TO hr_app, hr_ingest, hr_retrieval, hr_reporting;
