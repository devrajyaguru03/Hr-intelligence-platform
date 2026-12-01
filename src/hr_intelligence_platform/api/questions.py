"""Payloads for the planned question endpoint."""

from typing import Literal

from ..domain import Contract, Text
from ..domain.questions import QuestionOutcome


class QuestionRequest(Contract):
    """A user's question and optional source selection."""

    question: Text
    mode: Literal["auto", "document", "sql", "both"] = "auto"


QuestionResponse = QuestionOutcome
