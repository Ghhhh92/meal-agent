from pathlib import Path

import retrieval.pool as retrieval_pool
from dialog import constraint
from solver.schema import Ingredient, RecipeCard
from solver.scoring import score_candidates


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


def test_retrieval_relevance_reaches_solver_without_mutating_cached_cards(monkeypatch):
    cards = (
        RecipeCard(dish_id="a", name="a"),
        RecipeCard(dish_id="b", name="b", ingredients=[Ingredient(name="鸡肉", normalized="鸡肉")]),
    )
    monkeypatch.setattr(retrieval_pool, "_load_cards", lambda: cards)
    stack = _stack()
    stack.inventory.must_use = ["鸡肉"]
    result = retrieval_pool.candidates(stack)
    assert result[0].dish_id == "b" and result[0].retrieval_score == 8
    assert score_candidates(result, stack)[0].recipe.dish_id == "b"
    assert all(card.retrieval_score == 0 for card in cards)
