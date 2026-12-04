-- Self-service signup creates a fresh tenant. Company and job role are labels.
CREATE TABLE app.signup_profiles (
    email text PRIMARY KEY CHECK (length(email) BETWEEN 3 AND 254 AND email = lower(email)),
    employee_id text UNIQUE NOT NULL REFERENCES app.employee_accounts,
    company text NOT NULL CHECK (length(company) BETWEEN 1 AND 120),
    job_role text NOT NULL CHECK (length(job_role) <= 120)
);
ALTER TABLE app.signup_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.signup_profiles FORCE ROW LEVEL SECURITY;
CREATE POLICY signup_deployment ON app.signup_profiles TO hr_migrator
USING (true) WITH CHECK (true);
GRANT SELECT ON app.signup_profiles TO hr_app;
CREATE POLICY signup_email_lookup ON app.signup_profiles FOR SELECT TO hr_app
USING (email = nullif(current_setting('app.login_email',true),''));

-- Narrow provisioning operation, with server-generated scope and fixed grants.
CREATE FUNCTION app.register_account(p_email text, p_name text, p_company text,
    p_job_role text, p_password_hash text, p_correlation uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    account_id text := 'U' || substr(replace(gen_random_uuid()::text,'-',''),1,30);
    tenant uuid := gen_random_uuid();
    principal uuid := gen_random_uuid();
BEGIN
    IF p_email IS NULL OR length(p_email) NOT BETWEEN 3 AND 254
       OR p_email <> lower(p_email) OR p_email !~ '^[^[:space:]@]+@[^[:space:]@]+[.][^[:space:]@]+$'
       OR p_name IS NULL OR length(btrim(p_name)) NOT BETWEEN 1 AND 120
       OR p_company IS NULL OR length(btrim(p_company)) NOT BETWEEN 1 AND 120
       OR p_job_role IS NULL OR length(p_job_role) > 120
       OR p_password_hash IS NULL
       OR p_password_hash NOT LIKE '$argon2id$v=19$m=65536,t=3,p=4$%'
       OR length(p_password_hash) > 512 OR p_correlation IS NULL THEN
        RAISE EXCEPTION 'Invalid registration' USING ERRCODE = '22023';
    END IF;
    INSERT INTO app.identity_memberships
        (tenant_id,principal_id,issuer,subject,capabilities)
    VALUES (tenant,principal,'https://employees.internal',account_id,
        ARRAY['documents:read','documents:write','reports:read']);
    INSERT INTO app.employee_accounts
        (employee_id,name,role,tenant_id,principal_id,password_hash)
    VALUES (account_id,p_name,'hr_manager',tenant,principal,p_password_hash);
    INSERT INTO app.signup_profiles VALUES (p_email,account_id,p_company,p_job_role);
    INSERT INTO app.authentication_events
        (event_id,correlation_id,tenant_id,principal_id,action,outcome)
    VALUES (gen_random_uuid(),p_correlation,tenant,principal,'authentication','allowed');
    RETURN account_id;
END;
$$;
ALTER FUNCTION app.register_account(text,text,text,text,text,uuid) OWNER TO hr_migrator;
REVOKE ALL ON FUNCTION app.register_account(text,text,text,text,text,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.register_account(text,text,text,text,text,uuid) TO hr_app;
