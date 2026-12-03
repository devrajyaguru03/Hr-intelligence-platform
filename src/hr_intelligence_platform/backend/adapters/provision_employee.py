"""Administrator-only account provisioning; passwords never enter shell arguments."""

import argparse
from getpass import getpass
import os
from pathlib import Path
from secrets import token_urlsafe
import sys
import tempfile
from uuid import UUID, uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict

from .passwords import ArgonPasswords
from ..domain.employees import EMPLOYEE_ISSUER, EmployeeAccount


def provision(conn: psycopg.Connection, account: EmployeeAccount) -> None:
    """Create account, membership and redacted audit atomically; duplicates fail safely.

    Requires a trusted deployment connection; runtime accounts have no write grant.
    Existing accounts are never silently overwritten or granted new permissions.
    """
    capabilities = ["documents:read", "reports:read"]
    if account.role == "hr_manager":
        capabilities.append("documents:write")
    with conn.transaction():
        conn.execute("SET LOCAL statement_timeout = '5s'")
        conn.execute("INSERT INTO app.identity_memberships "
            "(tenant_id,principal_id,issuer,subject,capabilities) VALUES (%s,%s,%s,%s,%s)",
            (account.tenant_id, account.principal_id, EMPLOYEE_ISSUER, account.employee_id, capabilities))
        conn.execute("INSERT INTO app.employee_accounts "
            "(employee_id,name,role,tenant_id,principal_id,password_hash,active) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (account.employee_id, account.name, account.role, account.tenant_id,
             account.principal_id, account.password_hash, account.active))
        conn.execute("INSERT INTO app.authentication_events "
            "(event_id,correlation_id,tenant_id,principal_id,action,outcome) "
            "VALUES (%s,%s,%s,%s,'authorization','allowed')",
            (uuid4(), uuid4(), account.tenant_id, account.principal_id))


def main() -> int:
    """Provision an approved employee or isolated synthetic account, returning a safe exit code.

    Read MIGRATION_DATABASE_URL privately from process configuration. Test passwords
    are generated into an owner-readable temporary file; normal passwords are hidden prompts.
    """
    parser = argparse.ArgumentParser(description="Provision an administrator-approved employee")
    parser.add_argument("--test-account", action="store_true")
    parser.add_argument("--employee-id")
    parser.add_argument("--name")
    parser.add_argument("--role", choices=("employee", "hr_manager"), default="employee")
    parser.add_argument("--tenant", type=UUID)
    args = parser.parse_args()
    if args.test_account and any((args.employee_id, args.name, args.tenant)):
        parser.error("Test accounts always use a new isolated tenant")
    if not args.test_account and not all((args.employee_id, args.name, args.tenant)):
        parser.error("Employee ID, name and tenant are required")
    output: Path | None = None
    try:
        dsn = os.environ.get("MIGRATION_DATABASE_URL", "")
        config = conninfo_to_dict(dsn)
        if not dsn or config.get("service") or os.environ.get("PGSERVICE"):
            raise ValueError("Missing deployment configuration")
        local = config.get("host") in {"localhost", "127.0.0.1", "::1"} and (
            not config.get("hostaddr", os.environ.get("PGHOSTADDR")) or
            config.get("hostaddr", os.environ.get("PGHOSTADDR")) in {"localhost", "127.0.0.1", "::1"})
        if not local and (config.get("sslmode") != "verify-full" or
                          config.get("gssencmode", "disable") != "disable"):
            raise ValueError("Remote deployment requires verified TLS")
        password = token_urlsafe(24) if args.test_account else getpass("Password (15–128 characters): ")
        if not args.test_account and password != getpass("Repeat password: "):
            raise ValueError("Password confirmation failed")
        account = EmployeeAccount(employee_id="TEST-EMP-001" if args.test_account else args.employee_id,
            name="Synthetic Test Employee" if args.test_account else args.name,
            role="hr_manager" if args.test_account else args.role,
            tenant_id=uuid4() if args.test_account else args.tenant, principal_id=uuid4(),
            password_hash=ArgonPasswords().hash(password), active=True)
        if args.test_account:
            fd, filename = tempfile.mkstemp(prefix="hr-test-account-", suffix=".txt")
            output = Path(filename)
            with os.fdopen(fd, "w") as private:
                private.write(f"Employee ID: {account.employee_id}\nPassword: {password}\n"
                              f"Tenant: {account.tenant_id}\nRole: {account.role}\n")
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5, gssencmode="disable") as conn:
            provision(conn, account)
        sys.stdout.write("Employee account created.\n")
        if output:
            sys.stdout.write(f"Private test credentials saved to: {output}\n")
        return 0
    except (ValueError, psycopg.Error, OSError):
        if output:
            output.unlink(missing_ok=True)
        sys.stderr.write("Account provisioning failed. Check configuration, migrations and duplicate IDs.\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
