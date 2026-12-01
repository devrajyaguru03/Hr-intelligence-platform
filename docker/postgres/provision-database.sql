-- psql-only, run as DBA while connected to the dedicated application database.
-- DBNAME is psql's current database variable; identifier quoting is intentional.
REVOKE ALL ON DATABASE :"DBNAME" FROM PUBLIC;
REVOKE ALL ON DATABASE :"DBNAME" FROM hr_app, hr_ingest, hr_retrieval, hr_reporting;
GRANT CONNECT ON DATABASE :"DBNAME" TO hr_migrator, hr_app, hr_ingest, hr_retrieval, hr_reporting;
GRANT CREATE ON DATABASE :"DBNAME" TO hr_migrator;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM hr_app, hr_ingest, hr_retrieval, hr_reporting;
