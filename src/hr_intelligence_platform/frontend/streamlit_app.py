"""Authenticated Ask and Documents entry point; run with streamlit run."""

from hashlib import sha256

import streamlit as st

from hr_intelligence_platform.frontend.api_client import ClientError, connect
from hr_intelligence_platform.frontend.auth_contract import SESSION_COOKIE, cookie_name
from hr_intelligence_platform.frontend.login_client import FrontendSettings, lookup_session
from hr_intelligence_platform.frontend.session import Session
from hr_intelligence_platform.frontend.views import ask_view, documents_view, show_error


def _clear() -> None:
    # Widget values can contain HR questions: remove them as well as domain results.
    for key in list(st.session_state):
        del st.session_state[key]


def _handle(settings: FrontendSettings) -> str:
    value = st.context.cookies.get(cookie_name(SESSION_COOKIE, settings.login_url), "")
    return value if isinstance(value, str) and len(value) <= 128 else ""


def _identity(settings: FrontendSettings) -> str:
    handle = _handle(settings)
    if not handle:
        _clear()
        st.info("Sign in or create an account to continue.")
        st.link_button("Sign in", settings.login_url.rstrip("/") + "/login")
        st.stop()
    identity = sha256(handle.encode()).hexdigest()
    if st.session_state.get("blocked_identity") == identity:
        st.warning("Sign in again to continue.")
        st.link_button("Sign in", settings.login_url.rstrip("/") + "/login")
        st.stop()
    try:
        credentials = lookup_session(settings, handle)
    except ClientError as error:
        _clear()
        show_error(error)
        st.link_button("Sign in", settings.login_url.rstrip("/") + "/login")
        st.stop()
    if st.session_state.get("identity") != identity:
        _clear()
        st.session_state["identity"] = identity
        st.session_state["company"] = Session()
    return credentials.token


@st.fragment(run_every=1)
def _documents(settings: FrontendSettings) -> None:
    # Fragments execute independently: validate session before every poll/render.
    token = _identity(settings)
    session = st.session_state["company"]
    if st.sidebar.button("New chat", use_container_width=True):
        session.clear_question()
        st.session_state["view"] = "Chat"
    if st.sidebar.button("Chat", use_container_width=True):
        st.session_state["view"] = "Chat"
    if st.sidebar.button("Upload PDF", use_container_width=True):
        st.session_state["view"] = "Documents"
    with connect(settings.api_url, token) as api:
        documents_view(api, st.session_state["company"])
    _check_denial(settings)


def _check_denial(settings: FrontendSettings) -> None:
    session = st.session_state.get("company")
    if session and session.error and session.error.status in {401, 403}:
        error = session.error
        # Revoke broker credentials, so subsequent reruns cannot restore denied state.
        try:
            lookup_session(settings, _handle(settings), logout=True)
        except ClientError:
            pass  # The UI still fails closed if the login service is unavailable.
        _clear()
        st.session_state["blocked_identity"] = sha256(_handle(settings).encode()).hexdigest()
        show_error(error)
        st.link_button("Sign in again", settings.login_url.rstrip("/") + "/login")
        st.stop()


def main() -> None:
    """Render authenticated views, failing closed on missing configuration or identity."""
    st.set_page_config(page_title="Company Intelligence", page_icon="📚")
    st.title("Company Intelligence")
    try:
        settings = FrontendSettings.from_environment()
    except ValueError:
        _clear()
        st.error("The app needs configuration. Contact your administrator.")
        st.stop()
    token = _identity(settings)
    if st.sidebar.button("Sign out"):
        try:
            lookup_session(settings, _handle(settings), logout=True)
        except ClientError as error:
            _clear()
            st.session_state["blocked_identity"] = sha256(_handle(settings).encode()).hexdigest()
            show_error(error)
            st.stop()
        _clear()
        st.rerun()
    if st.session_state.get("view", "Chat") == "Chat":
        with connect(settings.api_url, token) as api:
            ask_view(api, session)
        _check_denial(settings)
    else:
        _documents(settings)


if __name__ == "__main__":
    main()
