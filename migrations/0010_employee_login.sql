-- Accounts are provisioned only by the deployment administrator. Runtime code
-- cannot change names, password hashes, roles, tenant bindings or capabilities.
CREATE TABLE app.employee_accounts (
    employee_id text PRIMARY KEY CHECK (employee_id ~ '^[A-Z0-9][A-Z0-9_-]{2,31}$'),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
    role text NOT NULL CHECK (role IN ('employee','hr_manager')),
    tenant_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    password_hash text NOT NULL CHECK (length(password_hash) BETWEEN 1 AND 512),
    active boolean NOT NULL DEFAULT true,
    FOREIGN KEY (tenant_id,principal_id) REFERENCES app.identity_memberships,
    UNIQUE (tenant_id,principal_id)
);
ALTER TABLE app.employee_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.employee_accounts FORCE ROW LEVEL SECURITY;
GRANT SELECT ON app.employee_accounts TO hr_app;
CREATE POLICY employee_lookup ON app.employee_accounts FOR SELECT TO hr_app
USING (employee_id = nullif(current_setting('app.employee_id',true),''));
CREATE POLICY employee_administration ON app.employee_accounts TO hr_migrator
USING (true) WITH CHECK (true);
CREATE POLICY employee_membership_administration ON app.identity_memberships TO hr_migrator
USING (true) WITH CHECK (true);
CREATE POLICY employee_provision_audit ON app.authentication_events FOR INSERT TO hr_migrator
WITH CHECK (true);

CREATE TABLE app.employee_sessions (
    token_hash text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    employee_id text NOT NULL REFERENCES app.employee_accounts,
    expires_at timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '1 hour')
        CHECK (expires_at <= clock_timestamp() + interval '1 hour'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX employee_sessions_expiry ON app.employee_sessions(expires_at);
ALTER TABLE app.employee_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.employee_sessions FORCE ROW LEVEL SECURITY;
GRANT SELECT, INSERT, DELETE ON app.employee_sessions TO hr_app;
CREATE POLICY session_lookup ON app.employee_sessions FOR SELECT TO hr_app
USING (token_hash = nullif(current_setting('app.session_hash',true),''));
CREATE POLICY session_revoke ON app.employee_sessions FOR DELETE TO hr_app
USING (token_hash = nullif(current_setting('app.session_hash',true),''));
CREATE POLICY session_create ON app.employee_sessions FOR INSERT TO hr_app
WITH CHECK (employee_id = nullif(current_setting('app.employee_id',true),'')
    AND EXISTS (SELECT 1 FROM app.employee_accounts a
        JOIN app.identity_memberships m USING (tenant_id,principal_id)
        WHERE a.employee_id = employee_sessions.employee_id AND a.active
        AND m.issuer = 'https://employees.internal' AND m.subject = a.employee_id
        AND m.revoked_at IS NULL));
