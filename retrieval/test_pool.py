from pathlib import Path

import retrieval.pool as retrieval_pool
from dialog import constraint


def _stack():
    return constraint.initial_stack(
        None,
        session_id="test",
        trace_id="test",
        now="2026-10-05T00:00:00",
        source_mode="explicit",
    )


def test_empty_pool_returns_empty_list(monkeypatch):
    monkeypatch.setattr(
        retrieval_pool,
        "CARDS_PATH",
        Path("/tmp/not-exist-recipe-cards.json"),
    )
    retrieval_pool._load_cards.cache_clear()

    assert retrieval_pool.candidates(_stack()) == []

    retrieval_pool._load_cards.cache_clear()


def test_normal_pool_returns_candidates():
    retrieval_pool._load_cards.cache_clear()

    result = retrieval_pool.candidates(_stack())

    assert len(result) > 0
