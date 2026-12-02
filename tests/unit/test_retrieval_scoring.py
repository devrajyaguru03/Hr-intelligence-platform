"""Independent recall arithmetic, including duplicate and cutoff behavior."""

import pytest

from evals.retrieval import recall_at_five


def test_recall_scores_only_distinct_top_five_labels():
    assert recall_at_five([1, 1, 9, 8, 7, 2], [1, 2]) == 0.5
    assert recall_at_five([], [1]) == 0
    assert recall_at_five([1, 2], [1, 2]) == 1
    with pytest.raises(ValueError):
        recall_at_five([], [])
