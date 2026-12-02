"""Least-privilege PostgreSQL retention adapter."""

import psycopg
from pydantic import ValidationError

from .postgres import DatabaseRole, PostgresConnector
from ..domain.errors import ProviderUnavailable
from ..domain.retention import RetentionPolicy, RetentionResult


class PostgresRetentionStore:
    """Call only the reviewed cleanup routine through the ingestion connector."""

    def __init__(self, connector: PostgresConnector) -> None:
        """Accept the ingestion role; raise ValueError for other connectors."""
        if connector.role != DatabaseRole.INGESTION:
            raise ValueError('Retention requires the ingestion database role')
        self._connector = connector

    def purge(self, policy: RetentionPolicy) -> RetentionResult:
        """Purge one validated batch; raise ValueError or safe ProviderUnavailable.

        The connector bounds statements and pool acquisition to five seconds.
        Database failures roll back content removal and its audit events together.
        """
        if not isinstance(policy, RetentionPolicy):
            raise ValueError('Validated retention policy required')
        try:
            with self._connector.claim_transaction() as conn:
                row = conn.execute('SELECT * FROM app.purge_retained(%s,%s)',
                                   (policy.days, policy.batch_size)).fetchone()
                if row is None:
                    raise ProviderUnavailable()
                result = RetentionResult(versions=row[0], embeddings=row[1])
                if max(result.versions, result.embeddings) > policy.batch_size:
                    raise ProviderUnavailable()
                return result
        except (psycopg.Error, ValidationError, IndexError, TypeError):
            raise ProviderUnavailable() from None
