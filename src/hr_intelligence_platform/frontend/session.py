"""Per-session interaction state, independent of Streamlit and network libraries."""

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from hr_intelligence_platform.backend.domain.indexing import JobStatus, Submission
from hr_intelligence_platform.backend.domain.questions import QuestionCommand, QuestionOutcome
from .api_client import ClientError, validate_pdf


class CompanyApi(Protocol):
    """Only operations needed by the interaction controller."""

    def ask(self, command: QuestionCommand) -> QuestionOutcome:
        """Return one verified answer or raise ClientError."""
        ...

    def upload(self, pdf: bytes, document_id: UUID | None = None) -> Submission:
        """Submit a PDF or raise ClientError."""
        ...

    def job(self, job_id: UUID) -> JobStatus:
        """Return authorized progress or raise ClientError."""
        ...


@dataclass(repr=False)
class Session:
    """Private interaction state; create one instance per browser session."""

    answer: QuestionOutcome | None = field(default=None, repr=False)
    question: str | None = field(default=None, repr=False)
    submission: Submission | None = None
    progress: JobStatus | None = None
    error: ClientError | None = None
    next_poll: float = 0
    poll_delay: float = 1
    _uploads: dict[str, Submission] = field(default_factory=dict, repr=False)

    def ask(self, api: CompanyApi, command: QuestionCommand) -> None:
        """Replace prior answer only on explicit submission, clearing stale errors."""
        self.clear_question()
        self.question = command.question
        try:
            self.answer = api.ask(command)
        except ClientError as error:
            self._fail(error)

    def upload(self, api: CompanyApi, pdf: bytes, document_id: UUID | None = None) -> None:
        """Remember successful submissions by content/revision across reruns."""
        self.error = None
        try:
            validate_pdf(pdf)
            key = sha256(pdf).hexdigest() + ":" + str(document_id)
            submission = self._uploads.get(key)
            if submission is None:
                submission = api.upload(pdf, document_id)
                # Keep retained metadata bounded during long sessions.
                if len(self._uploads) >= 32:
                    del self._uploads[next(iter(self._uploads))]
                self._uploads[key] = submission
            self.submission = submission
            self.progress = None
            self.next_poll, self.poll_delay = 0, 1
        except ClientError as error:
            self._fail(error)

    def poll(self, api: CompanyApi, now: float) -> None:
        """Poll only when due; stop at terminal states and back off to 30 seconds."""
        if (self.submission is None or now < self.next_poll or
                (self.progress is not None and self.progress.state in
                 {"complete", "failed", "superseded"})):
            return
        self.next_poll = now + self.poll_delay
        self.poll_delay = min(self.poll_delay * 2, 30)
        try:
            self.progress = api.job(self.submission.job_id)
            self.error = None
        except ClientError as error:
            if error.status in {403, 404}:
                self.submission = None
                self.progress = None
            self._fail(error)

    def _fail(self, error: ClientError) -> None:
        if error.status in {401, 403}:
            self.clear()
        self.error = error

    def clear(self) -> None:
        """Erase retained company results and upload history on identity loss/change."""
        self.clear_question()
        self.answer = self.submission = self.progress = self.error = None
        self._uploads.clear()
        self.next_poll, self.poll_delay = 0, 1

    def clear_question(self) -> None:
        """Discard the current exchange without interrupting an uploaded document job."""
        self.question = self.answer = self.error = None
