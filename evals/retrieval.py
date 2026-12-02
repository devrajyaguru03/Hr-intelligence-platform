"""Deterministic retrieval scoring; no LLM judge, API keys or provider calls."""

from collections.abc import Sequence
from typing import Hashable


def recall_at_five(actual: Sequence[Hashable], expected: Sequence[Hashable]) -> float:
    """Score distinct labeled evidence found in the first five actual results.

    Raise ValueError for an empty label set; empty-evidence cases are tested as
    authorization/abstention outcomes rather than assigning meaningless recall.
    """
    labels = set(expected)
    if not labels:
        raise ValueError("Recall requires at least one expected evidence label")
    return len(set(actual[:5]) & labels) / len(labels)
