-- One server-managed tenant binding per OIDC issuer/subject for the pilot.
-- Only a trusted DBA provisions/revokes membership; runtime logins cannot edit it.
CREATE TABLE app.identity_memberships (
    tenant_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    issuer text NOT NULL CHECK (length(issuer) BETWEEN 1 AND 2048),
    subject text NOT NULL CHECK (length(subject) BETWEEN 1 AND 255),
    capabilities text[] NOT NULL DEFAULT '{}',
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id, principal_id),
    UNIQUE (issuer, subject),
    CHECK (cardinality(capabilities) <= 3),
    CHECK (array_position(capabilities, NULL) IS NULL),
    CHECK (capabilities <@ ARRAY['documents:read','documents:write','reports:read']::text[])
);
ALTER TABLE app.identity_memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.identity_memberships FORCE ROW LEVEL SECURITY;
GRANT SELECT ON app.identity_memberships TO hr_app;
-- Identity settings are bound only after cryptographic verification by the API.
-- This bootstrap lookup does not trust or need a client tenant ID.
CREATE POLICY identity_self ON app.identity_memberships FOR SELECT TO hr_app
USING (issuer = nullif(current_setting('app.oidc_issuer', true), '')
   AND subject = nullif(current_setting('app.oidc_subject', true), ''));

-- Failed authentication can have no verified tenant. Keep these metadata-only
-- events separate from the tenant-scoped document audit ledger.
CREATE TABLE app.authentication_events (
    event_id uuid PRIMARY KEY,
    correlation_id uuid NOT NULL,
    actor_ref text CHECK (actor_ref ~ '^[0-9a-f]{64}$'),
    tenant_id uuid,
    principal_id uuid,
    action text NOT NULL CHECK (action IN ('authentication','authorization')),
    outcome text NOT NULL CHECK (outcome IN ('allowed','denied','failed')),
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((tenant_id IS NULL) = (principal_id IS NULL))
);
ALTER TABLE app.authentication_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.authentication_events FORCE ROW LEVEL SECURITY;
GRANT INSERT ON app.authentication_events TO hr_app;
CREATE POLICY authentication_append ON app.authentication_events FOR INSERT TO hr_app
WITH CHECK ((tenant_id IS NULL AND principal_id IS NULL
             AND app.scope_tenant() IS NULL AND app.scope_principal() IS NULL)
         OR (tenant_id = app.scope_tenant() AND principal_id = app.scope_principal()));
CREATE TRIGGER authentication_events_no_mutation
BEFORE UPDATE OR DELETE OR TRUNCATE ON app.authentication_events
FOR EACH STATEMENT EXECUTE FUNCTION app.reject_audit_mutation();
