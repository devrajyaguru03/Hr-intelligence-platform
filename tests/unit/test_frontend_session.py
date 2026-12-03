"""DEV-102 deterministic session isolation, duplicate prevention and backoff."""

from uuid import UUID

import pytest

from hr_intelligence_platform.backend.domain.indexing import JobStatus, Submission
from hr_intelligence_platform.backend.domain.questions import QuestionCommand, QuestionOutcome
from hr_intelligence_platform.frontend.api_client import ClientError
from hr_intelligence_platform.frontend.session import Session


class Api:
    def __init__(self):
        self.uploads, self.polls, self.questions = 0, 0, 0
        self.failure = None
        self.state = "running"
        self.submission = Submission(document_id=UUID(int=1), version_id=UUID(int=2), job_id=UUID(int=3))

    def ask(self, command):
        self.questions += 1
        if self.failure:
            raise self.failure
        return QuestionOutcome(run_id=UUID(int=4), route="clarify", status="clarification", answer="Specify dates.")

    def upload(self, pdf, document_id=None):
        self.uploads += 1
        if self.failure:
            raise self.failure
        return self.submission

    def job(self, job_id):
        self.polls += 1
        if self.failure:
            raise self.failure
        return JobStatus(**self.submission.model_dump(), state=self.state,
                         reason="invalid_pdf" if self.state == "failed" else None)


def test_two_sessions_do_not_share_answers_jobs_or_deduplication():
    first, second, api = Session(), Session(), Api()
    first.ask(api, QuestionCommand(question="Synthetic?"))
    first.upload(api, b"%PDF-1.7")
    assert first.answer and first.submission
    assert second.answer is None and second.submission is None
    second.upload(api, b"%PDF-1.7")
    assert api.uploads == 2
    first.clear()
    assert second.submission is not None


def test_reruns_duplicate_submit_and_revision_scope():
    session, api = Session(), Api()
    session.upload(api, b"%PDF-1.7")
    for now in [0, 0.1, 0.2, 1, 1.5, 2, 3]:
        session.poll(api, now)
    session.upload(api, b"%PDF-1.7")
    assert api.uploads == 1
    session.upload(api, b"%PDF-1.7", UUID(int=8))
    assert api.uploads == 2


@pytest.mark.parametrize("state", ["complete", "failed", "superseded"])
def test_terminal_jobs_stop_polling(state):
    session, api = Session(), Api()
    api.state = state
    session.upload(api, b"%PDF-1.7")
    session.poll(api, 0)
    session.poll(api, 100)
    assert api.polls == 1


def test_backoff_and_failure_retry_keep_job_id():
    session, api = Session(), Api()
    session.upload(api, b"%PDF-1.7")
    api.failure = ClientError(503)
    for now in [0, 1, 3, 7, 15, 31, 61]:
        session.poll(api, now)
    assert api.polls == 7 and session.poll_delay == 30
    assert session.submission.job_id == UUID(int=3)
    session.poll(api, 62)
    assert api.polls == 7
    api.failure = None
    session.poll(api, 91)
    assert session.error is None and session.progress.state == "running"


@pytest.mark.parametrize("status", [401, 403, 404])
def test_revoked_job_removes_old_evidence(status):
    session, api = Session(), Api()
    session.upload(api, b"%PDF-1.7")
    session.poll(api, 0)
    api.failure = ClientError(status)
    session.poll(api, 1)
    assert session.submission is None and session.progress is None
    assert session.error.status == status


def test_invalid_and_failed_uploads_can_be_corrected():
    session, api = Session(), Api()
    session.upload(api, b"not PDF")
    assert api.uploads == 0 and session.error.status == 415
    api.failure = ClientError(503)
    session.upload(api, b"%PDF-1.7")
    assert session.submission is None
    api.failure = None
    session.upload(api, b"%PDF-1.7")
    assert api.uploads == 2 and session.error is None


def test_new_question_failure_clears_previous_answer():
    session, api = Session(), Api()
    command = QuestionCommand(question="Synthetic?")
    session.ask(api, command)
    api.failure = ClientError(503)
    session.ask(api, command)
    assert session.answer is None and session.error.status == 503
