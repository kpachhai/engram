from bench.retrieval_eval import recall_at_k, reciprocal_rank


def test_recall_at_k_counts_relevant_in_top_k() -> None:
    assert recall_at_k(["a", "b", "c"], {"b", "z"}, k=2) == 0.5


def test_recall_at_k_empty_relevant_is_zero() -> None:
    assert recall_at_k(["a"], set(), k=5) == 0.0


def test_reciprocal_rank_first_hit() -> None:
    assert reciprocal_rank(["x", "y", "b"], {"b"}, k=10) == 1 / 3


def test_reciprocal_rank_outside_k_is_zero() -> None:
    assert reciprocal_rank(["x", "y", "b"], {"b"}, k=2) == 0.0
