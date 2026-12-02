"""Replay the real-reader recall gate with deterministic embeddings, without a judge.

This suite requires the same approved, disposable database configuration as the
integration tests. It deliberately reuses their corpus and real-role assertions
so evaluation and regression checks exercise the same public PassageReader.
"""

import pytest

from conftest import database
from test_authorization import authorized
from test_passage_retrieval import (
    DATA, corpus, test_exact_recall_at_five_and_closer_unauthorized_exclusion as _verify_recall,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", DATA["cases"], ids=lambda case: case["id"])
def test_retrieval_recall_gate(corpus, case, record_property):
    """Require recall@5 >= 90% and zero forbidden evidence from the real reader."""
    _verify_recall(corpus, case, record_property)
