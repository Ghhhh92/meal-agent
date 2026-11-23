import json
from functools import cache
from pathlib import Path

import pytest

from solver.schema import Ingredient, NutritionMember, RecipeCard
from verify import intake
from verify.diet import diet_violation, load_diet_classes
from verify.timing import analyze_steps, missing_main_steps


@cache
def _catalog():
    catalog = Path(__file__).resolve().parents[1] / "data/processed/recipe_cards.json"
    return {card["dish_id"]: card for card in json.loads(catalog.read_text(encoding="utf-8"))}


def test_partial_timing_does_not_hide_program_and_cooling():
    cards = _catalog()
    card = cards["r1041"]
    result = analyze_steps(tuple(card["steps"]))
    assert result.duration_min is card["duration_min"] is None
    assert {"设备程序", "冷却"} <= set(result.missing_stages)
    assert cards["r0004"]["duration_min"] is None  # 家常鲈鱼还有未计时的烧油步骤
    assert cards["r0009"]["duration_min"] is None  # 蒸菜卷只写了醒面时间
    assert cards["r0062"]["duration_min"] is None  # 韭菜香干只剩加入韭菜的末段


def test_ambiguous_repetition_cannot_be_counted_as_one_cycle():
    card = _catalog()["r1439"]
    result = analyze_steps(tuple(card["steps"]))
    assert result.duration_min is card["duration_min"] is None
    assert "重复操作" in result.missing_stages


@pytest.mark.parametrize(
    ("steps", "expected", "advance"),
    [
        (("切片用2分钟，然后蒸5–8分钟，再放凉3分钟",), 13, False),
        (("冷藏过夜，蒸10分钟",), None, True),
        (("浸泡八小时以上", "煮5分钟"), None, True),
        (("炒制30秒后再设置智能程序",), None, False),
        (("洗净后煮10分钟",), 10, False),
        (("蒸10分钟，再设置智能程序",), None, False),
        (("冷藏至凝固，然后蒸10分钟",), None, True),
        (("炸成金黄色，再烤20分钟",), None, False),
        (("冲好的浓缩咖啡与燕麦奶混合", "在锅里煮5分钟"), None, False),
        (("腌好的豆腐切丁，蒸10分钟",), None, True),
        (("把面团醒10分钟",), None, False),
        (("设置：2分钟/140℃爆香", "设置：5分/140℃烧煮"), 7, False),
        (("打发3分钟，将蛋糕糊倒入蛋糕模具。",), None, False),
        (("设置：30秒/8档研磨，重复上述设置5次。",), 3, False),
        (("蒸2分钟，再重复两遍。",), 6, False),
    ],
)
def test_timing_uses_independently_annotated_stages(steps, expected, advance):
    result = analyze_steps(steps)
    assert result.duration_min == expected
    assert result.prep_ahead_required == advance


@pytest.mark.parametrize(("recipe_id", "minutes"), [("r0005", 25), ("r0012", 8), ("r0261", 9), ("r1123", 7)])
def test_catalog_records_explicit_cooking_time(recipe_id, minutes):
    assert _catalog()[recipe_id]["duration_min"] == minutes


def test_main_ingredient_matches_preparation_variants_without_partial_name_guesses():
    ingredient = Ingredient(name="新鲜牡蛎", normalized="新鲜牡蛎", segment="主料")
    assert not missing_main_steps(("将牡蛎洗净，蒸8分钟",), [ingredient])
    ingredient = Ingredient(name="冷冻惠灵顿牛排", normalized="冷冻惠灵顿牛排", segment="主料")
    assert missing_main_steps(("放入惠灵顿酥皮，烤8分钟",), [ingredient])


@pytest.mark.parametrize("recipe_id", ["r0002", "r0038", "r0074", "r0135", "r0501"])
def test_vegan_rejects_unmarked_animal_derivatives_and_unverified_sauce(recipe_id):
    card = RecipeCard.model_validate(_catalog()[recipe_id])
    assert diet_violation(card, load_diet_classes()["vegan"]) is not None


@pytest.mark.parametrize(
    ("name", "allowed"),
    [
        ("椰奶", True), ("鸡腿菇", True), ("牛油果泥", True), ("肉桂粉", True),
        ("素蚝油", True), ("马蹄粉", True), ("牛油果泥加奶油", False),
        ("芝士粉", False), ("吉利丁粉", False), ("龟苓膏粉", False),
        ("人造黄油", False), ("杏仁奶加乳清", False),
        ("凤爪", False), ("蛏子", False), ("肋排段", False), ("澳洲带子", False),
    ],
)
def test_vegan_ingredient_evidence_on_vegetarian_labeled_cards(name, allowed):
    card = RecipeCard(
        dish_id="demo", name="演示", meat_veg="素",
        ingredients=[Ingredient(name=name, normalized=name)],
    )
    assert (diet_violation(card, load_diet_classes()["vegan"]) is None) == allowed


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
