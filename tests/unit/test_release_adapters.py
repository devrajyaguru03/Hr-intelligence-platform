"""DEV-105: HTTP executor and content-free experiment publication."""

from uuid import UUID
from types import SimpleNamespace
from langsmith.utils import LangSmithNotFoundError

from evals.api_worker import ApiWorkerExecutor
from evals.fixtures import load_fixtures
from evals.langsmith_release import publish_run
from evals.release_runner import WorkerCheck, run_suite
from hr_intelligence_platform.frontend.api_client import ClientError

from tests.unit.test_release_runner import SyntheticExecutor


def test_http_executor_uses_protected_page_for_inaccessible_object() -> None:
    """Score a 404 through the same public page route a user would call."""
    fixtures = load_fixtures()
    case = next(item for item in fixtures.selected.cases if item.http_status == 404)
    calls = []

    class Api:
        def page(self, ref):
            calls.append(ref)
            raise ClientError(404, UUID(int=1))

    class Environment:
        def prepare(self, selected):
            assert selected == case
            return (WorkerCheck("worker", True),)

        def cost_usd(self):
            return None

        def token_usage(self):
            return None

        def api(self, selected):
            return Api()

        def ranked_pages(self, selected):
            raise AssertionError("Denied reads cannot produce retrieval rankings")

        def page_ref(self, selected):
            from hr_intelligence_platform.backend.domain.evidence import PageRef
            target = next(d for d in fixtures.manifest.documents if d.version_id == selected.target_version_id)
            return PageRef(document_id=target.document_id, document_version_id=target.version_id, page=1)

    observed = ApiWorkerExecutor(fixtures, Environment()).execute(case)
    assert observed.http_status == 404 and observed.outcome is None
    assert calls[0].document_version_id == case.target_version_id


def test_http_executor_uses_question_route_for_normal_case() -> None:
    """Keep route selection inside the application rather than forcing the label."""
    fixtures = load_fixtures()
    case = fixtures.selected.cases[0]
    calls = []

    class Api:
        def ask(self, command):
            calls.append(command)
            return SyntheticExecutor().execute(case).outcome

    class Environment:
        def prepare(self, selected):
            return (WorkerCheck("worker", True),)

        def cost_usd(self):
            return None

        def token_usage(self):
            return None

        def api(self, selected):
            return Api()

        def ranked_pages(self, selected):
            return ((case.pages[0].version_id, case.pages[0].page),)

        def normalize(self, outcome):
            return outcome

    observed = ApiWorkerExecutor(fixtures, Environment()).execute(case)
    assert observed.outcome is not None and observed.outcome.route == "document"
    assert calls[0].mode == "auto"
    assert observed.ranked_pages is not None


def test_langsmith_payload_contains_only_approved_metadata() -> None:
    """Publish scores without questions, passages, tokens or answer prose."""
    result = run_suite(SyntheticExecutor())
    calls = []

    class Client:
        def has_dataset(self, *, dataset_name):
            return False

        def create_dataset(self, dataset_name, *, metadata):
            return SimpleNamespace(id=UUID(int=900), metadata=metadata)

        def read_example(self, reference):
            raise LangSmithNotFoundError("missing synthetic reference")

        def create_example(self, **kwargs):
            calls.append(("example", kwargs))

        def create_project(self, project_name, **kwargs):
            calls.append(("project", project_name, kwargs))

        def create_run(self, name, inputs, run_type, **kwargs):
            calls.append(("run", name, inputs, run_type, kwargs))

        def create_feedback(self, run_id, key, **kwargs):
            calls.append(("feedback", run_id, key, kwargs))

    publish_run(Client(), result, project="synthetic-evals", run_id=UUID(int=77))
    assert len([call for call in calls if call[0] == "feedback"]) == 18
    runs = [call for call in calls if call[0] == "run"]
    assert len(runs) == 18 and all(call[2] == {} for call in runs)
    assert all("reference_example_id" in call[4] for call in runs)
    payload = repr(calls)
    for forbidden in ("Employees receive", "How many", "Bearer", "synthetic-a"):
        assert forbidden not in payload
