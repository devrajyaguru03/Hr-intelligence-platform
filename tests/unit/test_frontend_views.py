"""Exercise actual Streamlit widgets with synthetic evidence and scripted services."""

from unittest.mock import Mock
from uuid import UUID

import pytest
from streamlit.testing.v1 import AppTest

from hr_intelligence_platform.backend.domain.evidence import DocumentEvidence
from hr_intelligence_platform.backend.domain.questions import BranchError, QuestionOutcome
from hr_intelligence_platform.frontend.api_client import ClientError
from hr_intelligence_platform.frontend.login_client import AccessSession
from hr_intelligence_platform.frontend.session import Session

ASK_SCRIPT = """
import streamlit as st
from hr_intelligence_platform.frontend.views import ask_view
ask_view(st.session_state['api'], st.session_state['company'])
"""


def app_for(script=ASK_SCRIPT):
    app = AppTest.from_string(script)
    app.session_state["api"] = Mock()
    app.session_state["company"] = Session()
    return app


@pytest.mark.parametrize("status", ["complete", "partial", "clarification", "insufficient_evidence"])
def test_answer_statuses_are_usable_and_reruns_do_not_resubmit(status):
    app = app_for()
    evidence = DocumentEvidence(document_id=UUID(int=1), document_version_id=UUID(int=2),
        page=1, chunk_id=UUID(int=3), excerpt="Synthetic leave policy.")
    outcome = QuestionOutcome(run_id=UUID(int=4), route="clarify" if status == "clarification"
        else "both" if status == "partial" else "document", status=status,
        answer="Synthetic answer", document_evidence=(evidence,) if status in {"complete", "partial"} else (),
        branch_errors=(BranchError(branch="sql", reason="timeout"),) if status == "partial" else ())
    api = app.session_state["api"]
    api.ask.return_value = outcome
    app.run()
    app.text_area[0].input("What is the synthetic policy?")
    app.button[0].click().run()
    assert not app.exception
    assert "Synthetic answer" in [text.value for text in app.text]
    assert len(app.subheader) == 1
    if status == "partial":
        assert "Partial" in app.subheader[0].value
        assert "timeout" in app.warning[0].value
        assert "Try the question again later" in app.info[0].value
        assert "run reference" in app.info[0].value
    app.run()
    assert api.ask.call_count == 1


def test_opening_revoked_citation_removes_retained_answer():
    app = app_for()
    evidence = DocumentEvidence(document_id=UUID(int=1), document_version_id=UUID(int=2),
        page=1, chunk_id=UUID(int=3), excerpt="Synthetic leave policy.")
    session = app.session_state["company"]
    session.answer = QuestionOutcome(run_id=UUID(int=4), route="document", status="complete",
        answer="Synthetic answer", document_evidence=(evidence,))
    app.session_state["api"].page.side_effect = ClientError(404)
    app.run()
    app.button[1].click().run()
    assert not app.exception
    assert session.answer is None
    assert "Synthetic answer" not in [text.value for text in app.text]
    assert app.error[0].value == "Item unavailable."


def test_question_error_is_safe_and_new_sessions_are_empty():
    first, second = app_for(), app_for()
    first.session_state["api"].ask.side_effect = ClientError(401)
    first.run()
    first.text_area[0].input("Synthetic question")
    first.button[0].click().run()
    second.run()
    assert not first.exception and not second.exception
    assert "expired" in first.error[0].value
    assert second.session_state["company"].answer is None
    assert not second.error


def test_missing_configuration_fails_closed(monkeypatch):
    monkeypatch.delenv("HR_API_URL", raising=False)
    app = AppTest.from_string("from hr_intelligence_platform.frontend.streamlit_app import main\nmain()")
    app.run()
    assert not app.exception
    assert "configuration" in app.error[0].value
    assert not app.text_area


def test_first_visit_shows_signin_without_expired_session_error(monkeypatch):
    from hr_intelligence_platform.frontend import streamlit_app
    monkeypatch.setenv("HR_API_URL", "https://api.test")
    monkeypatch.setenv("HR_LOGIN_PUBLIC_URL", "https://app.test")
    monkeypatch.setenv("HR_LOGIN_SERVICE_SECRET", "s" * 32)
    lookup = Mock()
    monkeypatch.setattr(streamlit_app, "lookup_session", lookup)
    app = AppTest.from_string("from hr_intelligence_platform.frontend.streamlit_app import main\nmain()")
    app.session_state["company"] = Session()
    app.run()
    assert not app.exception and not app.error and not app.text_area
    assert "Sign in" in app.info[0].value
    assert "company" not in app.session_state
    lookup.assert_not_called()


def test_expired_session_clears_previous_results(monkeypatch):
    from hr_intelligence_platform.frontend import streamlit_app
    monkeypatch.setenv("HR_API_URL", "https://api.test")
    monkeypatch.setenv("HR_LOGIN_PUBLIC_URL", "https://app.test")
    monkeypatch.setenv("HR_LOGIN_SERVICE_SECRET", "s" * 32)
    monkeypatch.setattr(streamlit_app, "_handle", lambda settings: "h" * 43)
    monkeypatch.setattr(streamlit_app, "lookup_session", Mock(side_effect=ClientError(401)))
    app = AppTest.from_string("from hr_intelligence_platform.frontend.streamlit_app import main\nmain()")
    app.session_state["company"] = Session()
    app.run()
    assert not app.exception
    assert "expired" in app.error[0].value
    assert "company" not in app.session_state
    assert not app.text_area


def test_authenticated_entry_and_signout(monkeypatch):
    from hr_intelligence_platform.frontend import streamlit_app
    monkeypatch.setenv("HR_API_URL", "https://api.test")
    monkeypatch.setenv("HR_LOGIN_PUBLIC_URL", "https://app.test")
    monkeypatch.setenv("HR_LOGIN_SERVICE_SECRET", "s" * 32)
    active = [True]
    def lookup(settings, handle, *, logout=False):
        if logout:
            active[0] = False
            return None
        if not active[0]:
            raise ClientError(401)
        return AccessSession(token="synthetic")
    monkeypatch.setattr(streamlit_app, "_handle", lambda settings: "h" * 43)
    monkeypatch.setattr(streamlit_app, "lookup_session", lookup)
    app = AppTest.from_string("from hr_intelligence_platform.frontend.streamlit_app import main\nmain()")
    app.run()
    assert not app.exception and app.text_area
    app.sidebar.button[0].click().run()
    assert not app.exception and not app.text_area
    assert "expired" in app.error[0].value


def test_documents_upload_failure_and_terminal_progress():
    from hr_intelligence_platform.backend.domain.indexing import JobStatus
    app = app_for("""
import streamlit as st
from hr_intelligence_platform.frontend.views import documents_view
documents_view(st.session_state['api'], st.session_state['company'])
""")
    session = app.session_state["company"]
    session.progress = JobStatus(document_id=UUID(int=1), version_id=UUID(int=2), job_id=UUID(int=3),
        state="failed", reason="image_only", total_pages=2)
    app.run()
    assert not app.exception
    assert "image only" in app.warning[0].value
    app.button[0].click().run()
    assert not app.exception
    assert app.error[0].value == "Choose a PDF first."
    app.session_state["api"].upload.assert_not_called()


def test_upload_widget_submits_once_then_retains_job_across_reruns():
    from hr_intelligence_platform.backend.domain.indexing import JobStatus, Submission
    app = app_for("""
import streamlit as st
from hr_intelligence_platform.frontend.views import documents_view
documents_view(st.session_state['api'], st.session_state['company'])
""")
    submission = Submission(document_id=UUID(int=1), version_id=UUID(int=2), job_id=UUID(int=3))
    api = app.session_state["api"]
    api.upload.return_value = submission
    api.job.return_value = JobStatus(**submission.model_dump(), state="running")
    app.run()
    app.file_uploader[0].upload("../../synthetic.pdf", b"%PDF-synthetic", "application/pdf")
    app.button[0].click().run()
    assert not app.exception
    assert app.session_state["company"].submission == submission
    app.run()
    assert not app.exception
    api.upload.assert_called_once_with(b"%PDF-synthetic", None)
    assert any(str(submission.job_id) in caption.value for caption in app.caption)


def test_report_evidence_displays_period_units_and_exact_results():
    from hr_intelligence_platform.backend.domain.evidence import ReportEvidence
    app = app_for()
    report = ReportEvidence.model_validate({"spec": {"metric_id": "headcount",
        "period": {"start": "2026-01-01", "end": "2026-01-31"}}, "unit": "people",
        "observed_at": "2026-02-01T00:00:00Z", "rows": [{"result": "12"}]})
    app.session_state["company"].answer = QuestionOutcome(run_id=UUID(int=4), route="sql",
        status="complete", answer="Synthetic headcount", report_evidence=(report,))
    app.run()
    assert not app.exception
    rendered = " ".join(text.value for text in app.text)
    for expected in ["headcount", "2026-01-31", "people", "12", "observed_at"]:
        assert expected in rendered


@pytest.mark.parametrize("reason,action", [
    ("encrypted", "unencrypted PDF"),
    ("image_only", "searchable PDF"),
    ("invalid_pdf", "Export a fresh PDF"),
    ("limit_exceeded", "smaller PDF"),
    ("unavailable", "Contact support with the job reference"),
])
def test_terminal_job_reasons_give_safe_next_steps_and_stop_polling(reason, action):
    from hr_intelligence_platform.backend.domain.indexing import JobStatus, Submission
    app = app_for("""
import streamlit as st
from hr_intelligence_platform.frontend.views import documents_view
documents_view(st.session_state['api'], st.session_state['company'])
""")
    submission = Submission(document_id=UUID(int=1), version_id=UUID(int=2), job_id=UUID(int=3))
    session = app.session_state["company"]
    session.submission = submission
    session.progress = JobStatus(**submission.model_dump(), state="failed", reason=reason)
    app.run()
    app.run()
    assert not app.exception
    assert action in app.info[0].value
    assert any(str(submission.job_id) in item.value for item in app.caption)
    app.session_state["api"].job.assert_not_called()
