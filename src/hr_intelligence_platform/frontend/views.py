"""Streamlit views over typed API operations and private interaction state."""

from time import monotonic
from uuid import UUID

import streamlit as st
from pydantic import ValidationError

from hr_intelligence_platform.backend.domain.evidence import PageRef
from hr_intelligence_platform.backend.domain.questions import QuestionCommand, QuestionOutcome
from .api_client import ApiClient, ClientError, MAX_PDF_BYTES
from .session import Session


def show_error(error: ClientError | None) -> None:
    """Display only controlled messages and a validated correlation identifier."""
    if error is not None:
        st.error(str(error))
        if error.correlation_id:
            st.caption(f"Support reference: {error.correlation_id}")


def ask_view(api: ApiClient, session: Session) -> None:
    """Render the current private exchange and submit with automatic source routing."""
    st.caption("Answers from your authorized company documents and reports.")
    question = st.chat_input("Ask about your company…", max_chars=8192)
    if question:
        try:
            command = QuestionCommand(question=question)
        except ValidationError:
            st.error("Enter a question of at most 8192 UTF-8 bytes.")
        else:
            with st.spinner("Checking available evidence…"):
                session.ask(api, command)
    if session.question is None:
        show_error(session.error)
        st.subheader("What would you like to know?")
        st.caption("Upload a PDF to ask about its contents, or ask about an available HR report. "
                   "For employee counts, include a reporting period, such as November 2026.")
        return
    with st.chat_message("user"):
        st.text(session.question)
    with st.chat_message("assistant"):
        show_error(session.error)
        if session.answer is not None:
            _show_answer(api, session, session.answer)


def _show_answer(api: ApiClient, session: Session, answer: QuestionOutcome) -> None:
    labels = {"complete": "Answer complete", "partial": "Partial answer — a source is unavailable",
              "clarification": "More information needed", "insufficient_evidence": "Insufficient evidence"}
    if answer.status != "complete":
        st.caption(labels[answer.status])
    # Plain text prevents retrieved/model content from introducing active links or HTML.
    st.text(answer.answer)
    if answer.status == "insufficient_evidence" and not answer.branch_errors:
        st.info("Upload a relevant PDF and wait until it is ready, or ask about an available "
                "company report with an explicit date range.")
    for error in answer.branch_errors:
        st.warning(f"{error.branch}: {error.reason.replace('_', ' ')}")
    if answer.status == "partial":
        st.info("Only the available source is included. Try the question again later; "
                "use the run reference below if you need support.")
    for index, evidence in enumerate(answer.document_evidence):
        with st.expander(f"Document evidence {index + 1} · page {evidence.page}"):
            st.text(evidence.excerpt)
            st.caption(f"Version: {evidence.document_version_id} · Chunk: {evidence.chunk_id}")
            if st.button("View source page", key=f"citation-{index}"):
                ref = PageRef(document_id=evidence.document_id,
                              document_version_id=evidence.document_version_id, page=evidence.page)
                try:
                    page = api.page(ref)
                except ClientError as error:
                    if error.status in {401, 403, 404}:
                        session.clear()
                    session.error = error
                    st.rerun()
                else:
                    for chunk in page.chunks:
                        st.text(chunk.excerpt)
    for index, evidence in enumerate(answer.report_evidence):
        with st.expander(f"Report evidence {index + 1} · {evidence.spec.metric_id}"):
            st.text(f"Period: {evidence.spec.period.start} to {evidence.spec.period.end}")
            st.text(f"Unit: {evidence.unit}")
            for item in evidence.spec.filters:
                st.text(f"Filter: {item.dimension} = {item.value}")
            for row in evidence.rows:
                group = ", ".join(f"{item.dimension}: {item.value}" for item in row.group)
                st.text(f"{group + ' · ' if group else ''}{row.result} {evidence.unit}")
            st.caption(f"Observed: {evidence.observed_at.isoformat()} · Catalog: {evidence.catalog_version}")
    st.caption(f"Run reference: {answer.run_id}")


def documents_view(api: ApiClient, session: Session) -> None:
    """Upload only on form submission and render retained job progress."""
    st.header("Documents")
    with st.form("upload", clear_on_submit=True):
        pdf = st.file_uploader("PDF (up to 10 MiB)", type=["pdf"], max_upload_size=10)
        with st.expander("Replace an existing document"):
            revision = st.text_input("Existing document ID (leave empty for a new PDF)")
        submitted = st.form_submit_button("Upload PDF")
    if submitted:
        try:
            document_id = UUID(revision.strip()) if revision.strip() else None
        except ValueError:
            st.error("Enter a valid document ID or leave it empty.")
        else:
            if pdf is None:
                st.error("Choose a PDF first.")
            elif pdf.size > MAX_PDF_BYTES:
                show_error(ClientError(413))
            else:
                with st.spinner("Submitting PDF…"):
                    session.upload(api, pdf.getvalue(), document_id)
    session.poll(api, monotonic())
    show_error(session.error)
    if session.submission is not None:
        st.caption(f"Document: {session.submission.document_id}")
        st.caption(f"Version: {session.submission.version_id}")
        st.caption(f"Job: {session.submission.job_id}")
    if session.progress is not None:
        progress = session.progress
        st.text(f"Status: {progress.state}")
        if progress.total_pages:
            st.text(f"Extracted pages: {len(progress.extracted_pages)} / {progress.total_pages}")
            st.text(f"Page coverage: {', '.join(map(str, progress.extracted_pages)) or 'none'}")
        st.text(f"Indexed chunks: {progress.indexed_chunks}")
        if progress.reason:
            st.warning(f"Processing stopped: {progress.reason.replace('_', ' ')}")
            next_steps = {
                "encrypted": "Upload an unencrypted PDF that you are authorized to share.",
                "image_only": "Upload a searchable PDF with selectable text; scanned images are unsupported.",
                "invalid_pdf": "Export a fresh PDF from the original document and upload it again.",
                "limit_exceeded": "Upload a smaller PDF with fewer pages or less content.",
                "unavailable": "Processing could not finish. Contact support with the job reference above.",
            }
            st.info(next_steps[progress.reason])
        elif progress.state == "complete":
            st.success("The document is ready.")
        elif progress.state == "superseded":
            st.info("A newer version replaced this upload.")
    st.caption("Status refreshes automatically with increasing intervals, up to 30 seconds.")
