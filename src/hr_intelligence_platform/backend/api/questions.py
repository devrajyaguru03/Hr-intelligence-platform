"""Payloads for the planned question endpoint."""

from ..domain.questions import QuestionCommand, QuestionOutcome


class QuestionRequest(QuestionCommand):
    """A user's question and optional source selection."""

QuestionResponse = QuestionOutcome
