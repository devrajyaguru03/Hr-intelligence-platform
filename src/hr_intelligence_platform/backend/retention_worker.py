"""Operator-invoked, bounded retention cleanup without model dependencies."""

from collections.abc import Mapping
from os import environ
import re
import sys

from .adapters.postgres import DatabaseRole
from .adapters.readiness import PostgresReadiness
from .adapters.resources import open_connector
from .adapters.retention import PostgresRetentionStore
from .application.ports import RetentionStore
from .domain.errors import ProviderUnavailable
from .domain.retention import RetentionPolicy, RetentionResult


def retention_policy(environment: Mapping[str, str]) -> RetentionPolicy:
    """Parse explicit operator days and optional batch size; raise ValueError if invalid.

    Missing days disables execution by failing before any database is opened.
    Neither configuration nor diagnostics include connection settings.
    """
    days = environment.get('HR_RETENTION_DAYS', '')
    batch = environment.get('HR_RETENTION_BATCH_SIZE', '25')
    if not re.fullmatch(r'[0-9]{1,5}', days) or not re.fullmatch(r'[0-9]{1,3}', batch):
        raise ValueError('Explicit retention configuration required')
    return RetentionPolicy(days=int(days), batch_size=int(batch))


def process_retention(store: RetentionStore, policy: RetentionPolicy) -> RetentionResult:
    """Execute one batch through the injected port; propagate safe store failures."""
    return store.purge(policy)


def main() -> int:
    """Purge one configured batch, returning 1 with a generic error on failure.

    Requires INGEST_DATABASE_URL and explicit HR_RETENTION_DAYS. Opens no model
    client and prints only committed version/embedding counts.
    """
    try:
        policy = retention_policy(environ)
        with open_connector(DatabaseRole.INGESTION) as connector:
            PostgresReadiness((connector,)).check()
            result = process_retention(PostgresRetentionStore(connector), policy)
        sys.stdout.write(f'Retention purged: {result.versions} versions, {result.embeddings} embeddings\n')
        return 0
    except (ProviderUnavailable, ValueError, RuntimeError):
        sys.stderr.write('Retention unavailable; check policy, schema and database configuration\n')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
