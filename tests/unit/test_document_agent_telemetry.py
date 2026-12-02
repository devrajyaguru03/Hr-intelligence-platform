"""Prove exporter redaction and immutable, resumable LangSmith golden publication."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from langsmith.utils import LangSmithNotFoundError

from evals.document_agent import load_goldens
from evals.langsmith_document_agent import publish_goldens, validate_cloud_goldens
from hr_intelligence_platform.backend.adapters.document_telemetry import export_document_trace, post_document_trace
from hr_intelligence_platform.backend.domain.document_agent import DocumentAgentResult, DocumentAgentSpan, DocumentToolCall


class DatasetClient:
    """In-memory LangSmith API fake, without an API key or external calls."""

    def __init__(self):
        self.dataset = None
        self.examples = {}
        self.created = 0

    def has_dataset(self, **kwargs):
        return self.dataset is not None

    def create_dataset(self, *args, **kwargs):
        self.dataset = SimpleNamespace(id=uuid4(), url="https://smith.langchain.com/synthetic-dataset",
                                       metadata=kwargs["metadata"])
        return self.dataset

    def read_dataset(self, **kwargs):
        return self.dataset

    def read_example(self, example_id):
        if example_id not in self.examples:
            raise LangSmithNotFoundError("Synthetic missing example")
        return self.examples[example_id]

    def create_example(self, *, example_id, dataset_id, inputs, reference_outputs, metadata, split):
        self.examples[example_id] = SimpleNamespace(id=example_id, dataset_id=dataset_id,
            inputs=inputs, outputs=reference_outputs, metadata=metadata)
        self.created += 1

    def list_examples(self, **kwargs):
        return list(self.examples.values())


def test_golden_publication_is_complete_and_idempotent():
    client, data = DatasetClient(), load_goldens()
    first = publish_goldens(client, data)
    assert client.created == len(data.cases) == 13
    assert publish_goldens(client, data) == first
    assert client.created == 13
    assert validate_cloud_goldens(client, data) == client.dataset.id


def test_golden_reference_drift_fails_without_overwrite():
    client, data = DatasetClient(), load_goldens()
    publish_goldens(client, data)
    next(iter(client.examples.values())).outputs["answer"] = "Unreviewed answer"
    with pytest.raises(ValueError, match="new dataset version"):
        publish_goldens(client, data)
    assert client.created == 13


def test_interrupted_golden_upload_resumes_without_duplicates():
    client, data = DatasetClient(), load_goldens()
    original = client.create_example
    def interrupt(**kwargs):
        if client.created == 3:
            raise RuntimeError("Synthetic interrupted upload")
        original(**kwargs)
    client.create_example = interrupt
    with pytest.raises(RuntimeError, match="interrupted"):
        publish_goldens(client, data)
    client.create_example = original
    publish_goldens(client, data)
    assert client.created == len(client.examples) == 13


def test_exporter_never_sends_payloads_or_scope(monkeypatch):
    tree = Mock()
    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.document_telemetry.RunTree", tree)
    result = DocumentAgentResult(run_id=uuid4(), status="candidate", candidate="Private HR answer",
        evidence=(load_goldens().evidence,), calls=(DocumentToolCall(name="search_passages",
            arguments={"query": "Private employee question", "k": 5}, outcome="ok"),),
        spans=(DocumentAgentSpan(name="search_passages", offset_seconds=0, duration_seconds=0.1,
                                 outcome="complete"),))
    post_document_trace(Mock(), result, 0.2, project="synthetic-test")
    payload = str(tree.call_args) + str(tree.return_value.create_child.call_args)
    assert "Private" not in payload
    assert load_goldens().evidence.excerpt not in payload
    assert "tenant_id" not in payload and "principal_id" not in payload
    assert tree.call_args.kwargs["inputs"] == tree.call_args.kwargs["outputs"] == {}


def test_export_failure_is_optional_and_safe(monkeypatch, caplog):
    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.document_telemetry.open_langsmith",
                        Mock(side_effect=RuntimeError("Synthetic sensitive error")))
    result = DocumentAgentResult(run_id=uuid4(), status="unavailable")
    assert export_document_trace(result, 0.1, {}) is False
    assert "sensitive" not in caplog.text


def test_manual_upload_allows_new_ids_but_rejects_duplicate_cases():
    from evals.langsmith_document_agent import validated_cloud_examples
    client, data = DatasetClient(), load_goldens()
    publish_goldens(client, data)
    for example in client.examples.values():
        example.id = uuid4()
    dataset_id, mapping = validated_cloud_examples(client, data)
    assert dataset_id == client.dataset.id
    assert set(mapping) == {case.id for case in data.cases}
    assert set(mapping.values()) == {example.id for example in client.examples.values()}
    rows = list(client.examples.values())
    rows[-1].metadata["case_id"] = rows[0].metadata["case_id"]
    with pytest.raises(ValueError, match="membership"):
        validated_cloud_examples(client, data)


def test_local_export_requires_no_cloud_and_preserves_payload(tmp_path):
    from json import loads
    from evals.langsmith_document_agent import export_goldens, example_payload
    data = load_goldens()
    path = tmp_path / "manual.jsonl"
    export_goldens(data, path)
    rows = [loads(line) for line in path.read_text().splitlines()]
    assert rows == [example_payload(data, case) for case in data.cases]


def test_shared_project_is_reused_and_bad_names_fail_before_io():
    from evals.langsmith_document_agent import evaluation_project
    client = Mock()
    client.has_project.return_value = True
    assert evaluation_project(client, "hr-document-agent") == "hr-document-agent"
    client.create_project.assert_not_called()
    client.has_project.return_value = False
    assert evaluation_project(client, "hr-document-agent") == "hr-document-agent"
    client.create_project.assert_called_once_with("hr-document-agent", metadata={"synthetic": True})
    client.reset_mock()
    with pytest.raises(ValueError):
        evaluation_project(client, "../sensitive")
    client.has_project.assert_not_called()


def test_trace_groups_runs_with_safe_id_and_current_revision(monkeypatch):
    from hr_intelligence_platform.backend.domain.document_agent import DOCUMENT_PROMPT_REVISION
    from hr_intelligence_platform.backend.adapters.model_config import ModelConfigurationError
    tree = Mock()
    monkeypatch.setattr("hr_intelligence_platform.backend.adapters.document_telemetry.RunTree", tree)
    result = DocumentAgentResult(run_id=uuid4(), status="insufficient_evidence")
    evaluation_id = uuid4()
    post_document_trace(Mock(), result, 0.1, project="hr-document-agent", evaluation_run_id=evaluation_id)
    metadata = tree.call_args.kwargs["extra"]["metadata"]
    assert metadata["evaluation_run_id"] == str(evaluation_id)
    assert metadata["prompt_revision"] == DOCUMENT_PROMPT_REVISION
    with pytest.raises(ModelConfigurationError):
        post_document_trace(Mock(), result, 0.1, project="hr-document-agent", evaluation_run_id="Private content")
