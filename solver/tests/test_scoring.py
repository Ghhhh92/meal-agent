"""Preference reversals and transparent scoring boundaries."""

import pytest

from solver.schema import RecipeCard
from solver.scoring import score_candidates
from solver.tests.test_contract import constraint_stack


@pytest.mark.parametrize("dimension", ["taste", "meat_veg", "temperature"])
def test_preference_reversal_changes_top1(dimension):
    cards = [
        RecipeCard(dish_id="a", name="辣荤热菜", raw_label=["香辣"], meat_veg="荤", temp="热"),
        RecipeCard(dish_id="b", name="清淡素凉菜", raw_label=["清淡"], meat_veg="素", temp="冷"),
    ]
    a, b = constraint_stack(), constraint_stack()
    if dimension == "taste":
        a.soft.taste = {"spicy": 1}
        b.soft.taste = {"light": 1}
    elif dimension == "meat_veg":
        a.structure.meat_veg_ratio.target = "1:0"
        b.structure.meat_veg_ratio.target = "0:1"
        a.structure.cold_hot_ratio.target = b.structure.cold_hot_ratio.target = "1:1"
    else:
        a.structure.cold_hot_ratio.target = "0:1"
        b.structure.cold_hot_ratio.target = "1:0"
        a.structure.meat_veg_ratio.target = b.structure.meat_veg_ratio.target = "1:1"
    first, second = score_candidates(cards, a)[0], score_candidates(cards, b)[0]
    print(f"{dimension}: {first.recipe.name} -> {second.recipe.name}")
    assert first.recipe.dish_id == "a"
    assert second.recipe.dish_id == "b"


@pytest.mark.parametrize(
    ("dimension", "positive", "negative", "nutrient"),
    [
        ("spicy", "椒麻", "不辣", None),
        ("sweet", "蜜汁", "低糖", "糖"),
        ("sodium", "椒盐", "少盐", "钠"),
        ("sour", "酸", "不酸", None),
        ("oil", "浓郁", "不油腻", "脂"),
        ("umami", "鲜香", "不鲜", None),
        ("light", "清淡", "不清淡", None),
    ],
)
def test_taste_evidence_and_negative_labels_take_precedence(
    dimension, positive, negative, nutrient
):
    stack = constraint_stack()
    stack.soft.taste = {dimension: 1}
    cards = [
        RecipeCard(dish_id="p", name="p", raw_label=[positive]),
        RecipeCard(dish_id="n", name="n", raw_label=[positive, negative]),
        RecipeCard(dish_id="u", name="辣字菜名但无标签"),
    ]
    parts = {c.recipe.dish_id: c.component_scores for c in score_candidates(cards, stack)}
    assert parts["p"][f"taste.{dimension}"] == 10
    assert parts["n"][f"taste.{dimension}"] == -10
    assert parts["u"][f"taste.{dimension}"] == 0
    if nutrient:
        cards = [
            RecipeCard(dish_id="p", name="p", nutrition_tendency={nutrient: 2}),
            RecipeCard(dish_id="n", name="n", nutrition_tendency={nutrient: -2}),
        ]
        parts = {c.recipe.dish_id: c.component_scores for c in score_candidates(cards, stack)}
        assert parts["p"][f"taste.{dimension}"] == 10
        assert parts["n"][f"taste.{dimension}"] == -10


def test_high_fat_is_not_light():
    stack = constraint_stack()
    stack.soft.taste = {"light": 1}
    card = RecipeCard(dish_id="a", name="a", raw_label=["清淡"], nutrition_tendency={"脂": 2})
    assert score_candidates([card], stack)[0].component_scores["taste.light"] == -10


@pytest.mark.parametrize(
    ("minutes", "expected"), [(0, 4), (10, 2), (20, 0), (30, -2), (100, -4), (None, -2)]
)
def test_time_boundaries_and_single_dish_budget_precedence(minutes, expected):
    stack = constraint_stack()
    stack.time_budget.max_minutes = 60
    stack.time_budget.per_dish_max_minutes = 20
    scored = score_candidates([RecipeCard(dish_id="a", name="a", duration_min=minutes)], stack)[0]
    assert scored.component_scores["time"] == expected


def test_total_budget_fallback_and_unknown_without_budget_is_neutral():
    stack = constraint_stack()
    card = RecipeCard(dish_id="a", name="a", duration_min=10)
    assert score_candidates([card], stack)[0].component_scores["time"] == 0
    stack.time_budget.max_minutes = 20
    assert score_candidates([card], stack)[0].component_scores["time"] == 2


def test_duplicate_best_representative_stable_ties_and_score_evidence():
    stack = constraint_stack()
    stack.soft.taste = {"spicy": 1}
    cards = [
        RecipeCard(dish_id="a", name="重名"),
        RecipeCard(dish_id="b", name="重名", raw_label=["辣"]),
        RecipeCard(dish_id="c", name="重名", raw_label=["辣"]),
        RecipeCard(dish_id="d", name="唯一"),
    ]
    before = [c.model_dump() for c in cards], stack.model_dump()
    scored = score_candidates(cards, stack)
    by_id = {c.recipe.dish_id: c for c in scored}
    assert by_id["b"].component_scores["duplicate_name"] == 0
    assert by_id["a"].component_scores["duplicate_name"] == -20
    assert by_id["c"].component_scores["duplicate_name"] == -20
    assert "match:taste.spicy" in by_id["b"].reason_codes
    assert "penalty:duplicate_name" in by_id["c"].penalty_codes
    for c in scored:
        assert c.score == pytest.approx(sum(c.component_scores.values()))
    assert ([c.model_dump() for c in cards], stack.model_dump()) == before
    neutral = [RecipeCard(dish_id=str(i), name=str(i)) for i in range(3)]
    assert [c.recipe.dish_id for c in score_candidates(neutral, stack)] == ["0", "1", "2"]


def test_method_coverage_caps_at_target_and_empty_pool():
    stack = constraint_stack()
    cards = [
        RecipeCard(dish_id="a", name="a", cook_method=["蒸", "蒸"]),
        RecipeCard(dish_id="b", name="b", cook_method=["蒸", "炖", "炒"]),
    ]
    parts = {c.recipe.dish_id: c.component_scores for c in score_candidates(cards, stack)}
    assert parts["a"]["method_diversity"] == 1
    assert parts["b"]["method_diversity"] == 2
    assert score_candidates([], stack) == []


@pytest.mark.parametrize("ratio", ["x:y", "1", "-1:2", "0:0", "1:2:3"])
def test_malformed_ratio_is_neutral(ratio):
    stack = constraint_stack()
    stack.structure.meat_veg_ratio.target = ratio
    card = RecipeCard(dish_id="a", name="a", meat_veg="荤")
    assert score_candidates([card], stack)[0].component_scores["meat_veg"] == 0


def test_scoring_never_performs_hard_filtering():
    stack = constraint_stack()
    stack.hard.allergens = ["鱼"]
    cards = [RecipeCard(dish_id="a", name="a", allergens=["鱼"])]
    assert len(score_candidates(cards, stack)) == 1
