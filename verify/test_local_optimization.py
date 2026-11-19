import json
from pathlib import Path

import pytest

from solver.schema import Ingredient, NutritionMember, RecipeCard
from verify import intake
from verify.timing import analyze_steps


def test_partial_timing_does_not_hide_program_and_cooling():
    catalog = Path(__file__).resolve().parents[1] / "data/processed/recipe_cards.json"
    cards = {card["dish_id"]: card for card in json.loads(catalog.read_text(encoding="utf-8"))}
    card = cards["r1041"]
    result = analyze_steps(tuple(card["steps"]))
    assert result.duration_min is card["duration_min"] is None
    assert {"设备程序", "冷却"} <= set(result.missing_stages)
    assert cards["r0004"]["duration_min"] is None  # 家常鲈鱼还有未计时的烧油步骤
    assert cards["r0062"]["duration_min"] is None  # 韭菜香干只剩加入韭菜的末段


@pytest.mark.parametrize(
    ("steps", "expected", "advance"),
    [
        (("切片用2分钟，然后蒸5–8分钟，再放凉3分钟",), 13, False),
        (("冷藏过夜，蒸10分钟",), None, True),
        (("浸泡八小时以上", "煮5分钟"), None, True),
        (("炒制30秒后再设置智能程序",), None, False),
        (("洗净后煮10分钟",), None, False),
    ],
)
def test_timing_uses_independently_annotated_stages(steps, expected, advance):
    result = analyze_steps(steps)
    assert result.duration_min == expected
    assert result.prep_ahead_required == advance


def test_intake_uses_weight_units_preserves_zero_and_splits_two_to_one(monkeypatch):
    monkeypatch.setattr(intake, "_references", lambda: {
        "recipes": {"demo": {"甲食材": "test"}},
        "foods": {"test": {"per_100g": {"protein_g": 12, "sodium_mg": 60, "sugar_g": 0}}},
    })
    card = RecipeCard(dish_id="demo", name="演示",
                      ingredients=[Ingredient(name="甲食材", normalized="甲食材", amount_text="0.3kg")])
    members = [NutritionMember(name="大份", share=2, max_sodium_mg=100),
               NutritionMember(name="小份", min_protein_g=10)]
    first, second = intake.estimate_meal([card], members)
    assert (first["protein_g"], second["protein_g"]) == (24, 12)
    assert (first["sodium_mg"], second["sodium_mg"]) == (120, 60)
    assert first["sugar_g"] == 0 and first["fiber_g"] is None
    assert "钠未达到填写的目标" in intake.intake_notes([card], members)[1]
    assert "蛋白质达到填写的目标" in intake.intake_notes([card], members)[2]
    card.ingredients[0].amount_text = "适量"
    assert intake.recipe_intake(card)["protein_g"] is None
