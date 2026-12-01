-- Run once per cluster as an administrator, before migrations. No passwords here.
-- Existing roles must already satisfy these constraints; never silently demote one.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hr_migrator') THEN
        CREATE ROLE hr_migrator LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hr_app') THEN
        CREATE ROLE hr_app LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hr_ingest') THEN
        CREATE ROLE hr_ingest LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hr_retrieval') THEN
        CREATE ROLE hr_retrieval LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hr_reporting') THEN
        CREATE ROLE hr_reporting LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    IF EXISTS (
        SELECT FROM pg_roles r WHERE r.rolname IN
            ('hr_migrator', 'hr_app', 'hr_ingest', 'hr_retrieval', 'hr_reporting')
        AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
             OR r.rolbypassrls OR r.rolinherit OR NOT r.rolcanlogin
             OR EXISTS (SELECT FROM pg_auth_members m WHERE m.member = r.oid))
    ) THEN
        RAISE EXCEPTION 'Unsafe pre-existing database role configuration';
    END IF;
    IF EXISTS (
        SELECT FROM pg_roles r WHERE r.rolname IN
            ('hr_app', 'hr_ingest', 'hr_retrieval', 'hr_reporting')
        AND (EXISTS (SELECT FROM pg_class c WHERE c.relowner = r.oid)
             OR EXISTS (SELECT FROM pg_proc p WHERE p.proowner = r.oid)
             OR EXISTS (SELECT FROM pg_namespace n WHERE n.nspowner = r.oid)
             OR EXISTS (SELECT FROM pg_database d WHERE d.datdba = r.oid))
    ) THEN
        RAISE EXCEPTION 'Runtime database roles must not own objects';
    END IF;
END;
$$;

ALTER ROLE hr_migrator SET search_path = pg_catalog, public;
ALTER ROLE hr_app SET search_path = pg_catalog, public;
ALTER ROLE hr_ingest SET search_path = pg_catalog, public;
ALTER ROLE hr_retrieval SET search_path = pg_catalog, public;
ALTER ROLE hr_reporting SET search_path = pg_catalog, public;
ALTER ROLE hr_app SET statement_timeout = '5s';
ALTER ROLE hr_ingest SET statement_timeout = '5s';
ALTER ROLE hr_retrieval SET statement_timeout = '5s';
ALTER ROLE hr_reporting SET statement_timeout = '5s';
