-- Administrator-curated facts, not a new ingestion interface. Dates are local
-- Asia/Kolkata business dates. ended_on is the first day no longer employed.
CREATE TABLE reporting.employees (
    tenant_id uuid NOT NULL,
    employee_id uuid NOT NULL,
    hired_on date NOT NULL CHECK (isfinite(hired_on)),
    ended_on date CHECK (isfinite(ended_on) AND ended_on > hired_on),
    department text NOT NULL CHECK (length(btrim(department)) BETWEEN 1 AND 128
                                    AND department = btrim(department)),
    location text NOT NULL CHECK (length(btrim(location)) BETWEEN 1 AND 128
                                  AND location = btrim(location)),
    PRIMARY KEY (tenant_id, employee_id)
);
CREATE TABLE reporting.leave_days (
    tenant_id uuid NOT NULL,
    employee_id uuid NOT NULL,
    leave_date date NOT NULL CHECK (isfinite(leave_date)),
    leave_type text NOT NULL CHECK (length(btrim(leave_type)) BETWEEN 1 AND 128
                                    AND leave_type = btrim(leave_type)),
    days numeric(3,2) NOT NULL CHECK (days > 0 AND days <= 1),
    status text NOT NULL CHECK (status IN ('approved','rejected','cancelled')),
    PRIMARY KEY (tenant_id, employee_id, leave_date),
    FOREIGN KEY (tenant_id, employee_id) REFERENCES reporting.employees
);
CREATE INDEX leave_days_period ON reporting.leave_days (tenant_id, leave_date);
ALTER TABLE reporting.employees ENABLE ROW LEVEL SECURITY;
ALTER TABLE reporting.employees FORCE ROW LEVEL SECURITY;
ALTER TABLE reporting.leave_days ENABLE ROW LEVEL SECURITY;
ALTER TABLE reporting.leave_days FORCE ROW LEVEL SECURITY;

-- Views retain the non-bypass migration owner's permissions. Forced RLS still
-- applies to that owner. Membership is rechecked on every SELECT, not cached
-- from a previous API authentication. Runtime users cannot edit memberships.
CREATE POLICY reporting_membership ON app.identity_memberships FOR SELECT TO hr_migrator
USING (tenant_id = app.scope_tenant() AND principal_id = app.scope_principal()
       AND revoked_at IS NULL AND 'reports:read' = ANY(capabilities));
CREATE POLICY reporting_employees ON reporting.employees FOR SELECT TO hr_migrator
USING (tenant_id = app.scope_tenant() AND EXISTS (
    SELECT 1 FROM app.identity_memberships m
    WHERE m.tenant_id = employees.tenant_id AND m.principal_id = app.scope_principal()
      AND m.revoked_at IS NULL AND 'reports:read' = ANY(m.capabilities)
));
CREATE POLICY reporting_leave ON reporting.leave_days FOR SELECT TO hr_migrator
USING (tenant_id = app.scope_tenant() AND EXISTS (
    SELECT 1 FROM app.identity_memberships m
    WHERE m.tenant_id = leave_days.tenant_id AND m.principal_id = app.scope_principal()
      AND m.revoked_at IS NULL AND 'reports:read' = ANY(m.capabilities)
));

CREATE FUNCTION reporting.requested_period() RETURNS TABLE (start_date date, end_date date)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    first_day text := current_setting('reporting.start_date', true);
    last_day text := current_setting('reporting.end_date', true);
BEGIN
    -- Strict ISO dates avoid DateStyle-dependent interpretation and infinities.
    IF first_day IS NULL OR last_day IS NULL
       OR first_day !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
       OR last_day !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN RETURN; END IF;
    start_date := first_day::date;
    end_date := last_day::date;
    IF start_date <= end_date THEN RETURN NEXT; END IF;
EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN RETURN;
END;
$$;
REVOKE ALL ON FUNCTION reporting.requested_period() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reporting.requested_period() TO hr_reporting;

-- Filters are applied BEFORE aggregation and suppression. Grouping flags
-- distinguish a grand total from an actual dimension. No individual IDs escape.
CREATE VIEW reporting.headcount_v1 WITH (security_barrier=true, security_invoker=false) AS
SELECT p.start_date AS period_start, p.end_date AS period_end,
       e.department, e.location,
       grouping(e.department) AS department_total, grouping(e.location) AS location_total,
       count(*)::numeric AS result, 'people'::text AS unit
FROM reporting.employees e CROSS JOIN reporting.requested_period() p
WHERE e.hired_on <= p.end_date AND (e.ended_on IS NULL OR e.ended_on > p.end_date)
  AND (nullif(current_setting('reporting.department', true), '') IS NULL
       OR e.department = current_setting('reporting.department', true))
  AND (nullif(current_setting('reporting.location', true), '') IS NULL
       OR e.location = current_setting('reporting.location', true))
  AND nullif(current_setting('reporting.leave_type', true), '') IS NULL
GROUP BY p.start_date, p.end_date, CUBE(e.department, e.location)
HAVING count(DISTINCT e.employee_id) >= 5;

CREATE VIEW reporting.leave_usage_v1 WITH (security_barrier=true, security_invoker=false) AS
SELECT p.start_date AS period_start, p.end_date AS period_end,
       e.department, e.location,
       grouping(e.department) AS department_total, grouping(e.location) AS location_total,
       sum(l.days) AS result, 'days'::text AS unit
FROM reporting.leave_days l JOIN reporting.employees e
  ON e.tenant_id = l.tenant_id AND e.employee_id = l.employee_id
CROSS JOIN reporting.requested_period() p
WHERE l.status = 'approved' AND l.leave_date BETWEEN p.start_date AND p.end_date
  AND e.hired_on <= l.leave_date AND (e.ended_on IS NULL OR e.ended_on > l.leave_date)
  AND (nullif(current_setting('reporting.department', true), '') IS NULL
       OR e.department = current_setting('reporting.department', true))
  AND (nullif(current_setting('reporting.location', true), '') IS NULL
       OR e.location = current_setting('reporting.location', true))
  AND (nullif(current_setting('reporting.leave_type', true), '') IS NULL
       OR l.leave_type = current_setting('reporting.leave_type', true))
GROUP BY p.start_date, p.end_date, CUBE(e.department, e.location)
HAVING count(DISTINCT l.employee_id) >= 5;

REVOKE ALL ON reporting.employees, reporting.leave_days,
    reporting.headcount_v1, reporting.leave_usage_v1 FROM PUBLIC,
    hr_app, hr_ingest, hr_retrieval, hr_reporting;
GRANT SELECT ON reporting.headcount_v1, reporting.leave_usage_v1 TO hr_reporting;
