"""Offline retention policy, adapter and operator-command contracts."""

from contextlib import contextmanager
from unittest.mock import Mock

import psycopg
import pytest

from hr_intelligence_platform.backend import retention_worker as worker
from hr_intelligence_platform.backend.adapters.postgres import DatabaseRole
from hr_intelligence_platform.backend.adapters.retention import PostgresRetentionStore
from hr_intelligence_platform.backend.domain.errors import ProviderUnavailable
from hr_intelligence_platform.backend.domain.retention import RetentionPolicy, RetentionResult


@pytest.fixture
def storage():
    connection = Mock()
    connector = Mock(role=DatabaseRole.INGESTION)
    @contextmanager
    def transaction():
        yield connection
    connector.claim_transaction.side_effect = transaction
    return PostgresRetentionStore(connector), connection, connector


@pytest.mark.parametrize('environment', [
    {}, {'HR_RETENTION_DAYS': '0'}, {'HR_RETENTION_DAYS': '-1'},
    {'HR_RETENTION_DAYS': '36501'}, {'HR_RETENTION_DAYS': '1.5'},
    {'HR_RETENTION_DAYS': "1; DROP SCHEMA app; --"},
    {'HR_RETENTION_DAYS': '1' * 10000}, {'HR_RETENTION_DAYS': ' 30'},
    {'HR_RETENTION_DAYS': '30', 'HR_RETENTION_BATCH_SIZE': '101'},
    {'HR_RETENTION_DAYS': '30', 'HR_RETENTION_BATCH_SIZE': '0'},
])
def test_operator_policy_rejects_missing_invalid_and_malicious_input(environment):
    with pytest.raises(ValueError):
        worker.retention_policy(environment)


def test_policy_defaults_and_immutability():
    policy = worker.retention_policy({'HR_RETENTION_DAYS': '30'})
    assert policy == RetentionPolicy(days=30, batch_size=25)
    assert worker.retention_policy({'HR_RETENTION_DAYS': '36500',
                                    'HR_RETENTION_BATCH_SIZE': '100'}).batch_size == 100
    with pytest.raises(ValueError):
        policy.days = 1
    for value in (True, '30', 1.5):
        with pytest.raises(ValueError):
            RetentionPolicy(days=value)


def test_purge_parameterizes_policy_and_returns_validated_counts(storage):
    store, conn, connector = storage
    conn.execute.return_value.fetchone.return_value = (2, 1)
    result = worker.process_retention(store, RetentionPolicy(days=30, batch_size=3))
    assert result == RetentionResult(versions=2, embeddings=1)
    conn.execute.assert_called_once_with('SELECT * FROM app.purge_retained(%s,%s)', (30, 3))
    connector.transaction.assert_not_called()


@pytest.mark.parametrize('row', [None, (-1, 0), (True, 0), ('1', 0), (101, 0), (2,), (26, 0)])
def test_malformed_or_unbounded_database_results_fail_closed(storage, row):
    store, conn, _ = storage
    conn.execute.return_value.fetchone.return_value = row
    with pytest.raises(ProviderUnavailable):
        store.purge(RetentionPolicy(days=30))


def test_database_diagnostics_and_invalid_policy_never_leak(storage, caplog):
    store, conn, connector = storage
    with pytest.raises(ValueError):
        store.purge({'days': 1})
    connector.claim_transaction.assert_not_called()
    conn.execute.side_effect = psycopg.OperationalError('private synthetic credential and HR text')
    with pytest.raises(ProviderUnavailable) as caught:
        store.purge(RetentionPolicy(days=1))
    assert 'private synthetic' not in str(caught.value) + caplog.text


@pytest.mark.parametrize('role', [DatabaseRole.APPLICATION, DatabaseRole.RETRIEVAL, DatabaseRole.REPORTING])
def test_wrong_database_roles_cannot_construct_retention_adapter(role):
    with pytest.raises(ValueError):
        PostgresRetentionStore(Mock(role=role))


def test_missing_configuration_opens_no_resources(monkeypatch, capsys):
    monkeypatch.delenv('HR_RETENTION_DAYS', raising=False)
    resources = Mock()
    monkeypatch.setattr(worker, 'open_connector', resources)
    assert worker.main() == 1
    resources.assert_not_called()
    assert capsys.readouterr().err == 'Retention unavailable; check policy, schema and database configuration\n'


@pytest.mark.parametrize('fails', [False, True])
def test_command_checks_readiness_closes_resources_and_prints_only_counts(monkeypatch, capsys, fails):
    monkeypatch.setenv('HR_RETENTION_DAYS', '30')
    monkeypatch.delenv('HR_RETENTION_BATCH_SIZE', raising=False)
    connector, probe, store = Mock(), Mock(), Mock()
    closed = []
    @contextmanager
    def resources(role):
        assert role == DatabaseRole.INGESTION
        try:
            yield connector
        finally:
            closed.append(True)
    store.purge.return_value = RetentionResult(versions=2, embeddings=3)
    if fails:
        store.purge.side_effect = ProviderUnavailable()
    monkeypatch.setattr(worker, 'open_connector', resources)
    monkeypatch.setattr(worker, 'PostgresReadiness', Mock(return_value=probe))
    monkeypatch.setattr(worker, 'PostgresRetentionStore', Mock(return_value=store))
    assert worker.main() == int(fails)
    probe.check.assert_called_once_with()
    assert closed == [True]
    output = capsys.readouterr()
    assert 'private' not in output.out + output.err
    assert output.out == ('' if fails else 'Retention purged: 2 versions, 3 embeddings\n')
