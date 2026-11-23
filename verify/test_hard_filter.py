"""前置硬约束过滤的验收：真实数据跑 B3 验收标准，打桩数据跑四类违规。"""

from __future__ import annotations

import pytest

from verify.allergen_match import allergen_hits, expand_allergens
from verify.conftest import make_card, make_hard
from verify.hard_filter import (
    filter_candidates,
    partition_candidates,
    violations_for_card,
)

# ── B3 验收（真实词表 + 真实 2000 条菜谱卡片）─────────────────────────────


def test_seafood_allergy_filters_shrimp_crab_clam(real_cards, real_tables):
    hard = make_hard(allergens=expand_allergens(["海鲜"], real_tables))
    kept, dropped = partition_candidates(real_cards, hard, real_tables)

    assert dropped, "海鲜过敏应剔掉一批菜"
    atoms = set(hard.allergens)
    for card in kept:
        assert not allergen_hits(card, atoms, real_tables), f"漏过滤：{card.name}"
    dropped_names = {card.name for card, _ in dropped}
    assert any("虾" in name for name in dropped_names)


def test_crab_allergy_keeps_shrimp(real_cards, real_tables):
    hard = make_hard(allergens=expand_allergens(["螃蟹"], real_tables))
    kept, dropped = partition_candidates(real_cards, hard, real_tables)

    assert dropped, "螃蟹过敏应剔掉含蟹的菜"
    for _card, violations in dropped:
        assert all(v.constraint == "蟹" for v in violations)
    shrimp_kept = [
        card for card in kept if any("虾" in (i.normalized or i.name) for i in card.ingredients)
    ]
    assert shrimp_kept, "螃蟹过敏不应误杀虾"


def test_empty_pool_returns_empty(real_tables):
    hard = make_hard(allergens=["花生"])
    assert filter_candidates([], hard, real_tables) == []


def test_no_constraints_passes_everything(real_cards, real_tables):
    assert len(filter_candidates(real_cards, make_hard(), real_tables)) == len(real_cards)


def test_order_is_preserved(real_cards, real_tables):
    hard = make_hard(allergens=expand_allergens(["海鲜"], real_tables))
    kept = filter_candidates(real_cards, hard, real_tables)
    order = {card.dish_id: i for i, card in enumerate(real_cards)}
    assert [order[c.dish_id] for c in kept] == sorted(order[c.dish_id] for c in kept)


# ── 四类违规（打桩卡片）──────────────────────────────────────────────────


def test_allergen_violation(real_tables):
    card = make_card(ingredients=(("花生米", "花生"),))
    violations = violations_for_card(card, make_hard(allergens=["花生"]), real_tables)
    assert [(v.kind, v.constraint, v.evidence) for v in violations] == [
        ("allergen", "花生", "花生米")
    ]


def test_forbidden_ingredient_violation(real_tables):
    card = make_card(ingredients=(("香菜", "香菜"), ("盐", "盐")))
    violations = violations_for_card(card, make_hard(forbidden_ingredients=["香菜"]), real_tables)
    assert [(v.kind, v.constraint) for v in violations] == [("forbidden_ingredient", "香菜")]


def test_forbidden_tag_spicy_by_label(real_tables):
    card = make_card(raw_label=("晚餐", "辣"))
    violations = violations_for_card(card, make_hard(forbidden_tags=["spicy"]), real_tables)
    assert [(v.kind, v.constraint, v.evidence) for v in violations] == [
        ("forbidden_tag", "spicy", "辣")
    ]


def test_forbidden_tag_spicy_by_ingredient(real_tables):
    card = make_card(name="家常小炒", ingredients=(("小米辣", "小米辣"),))
    violations = violations_for_card(card, make_hard(forbidden_tags=["spicy"]), real_tables)
    assert [(v.kind, v.evidence) for v in violations] == [("forbidden_tag", "小米辣")]


def test_forbidden_tag_unknown_tag_not_filtered(real_tables):
    card = make_card(raw_label=("辣",))
    violations = violations_for_card(card, make_hard(forbidden_tags=["未定义标签"]), real_tables)
    assert violations == []


def test_clinical_thresholds(real_tables):
    high_sodium = make_card(tendency={"钠": 2})
    mid_sodium = make_card(tendency={"钠": 1})
    unknown = make_card()  # 全 null

    low = make_hard(clinical={"sodium": "low"})
    strict = make_hard(clinical={"sodium": "strict_low"})

    assert [v.kind for v in violations_for_card(high_sodium, low, real_tables)] == ["clinical"]
    assert violations_for_card(mid_sodium, low, real_tables) == []
    assert [v.kind for v in violations_for_card(mid_sodium, strict, real_tables)] == ["clinical"]
    # 倾向未知不判违规——无法证明的事不当事实报
    assert violations_for_card(unknown, strict, real_tables) == []


def test_clinical_non_harmful_dims_not_filtered(real_tables):
    card = make_card(tendency={"蛋白": 2, "纤维": 2})
    hard = make_hard(clinical={"protein": "high", "fiber": "high"})
    assert violations_for_card(card, hard, real_tables) == []


# ── 忌口同义归一：蒜/葱 的细分写法（2026-11-23）──────────────────────────
#
# 线上「不吃蒜」仍推荐「蚝油生菜（蒜蓉 10g）」——配料里 95 种蒜/葱写法，
# 而 allergen_alias 里一条都没有，归一后对不上。


@pytest.mark.parametrize(
    ("forbidden", "ingredient", "kept_name"),
    [
        ("蒜", "蒜蓉", "清炒时蔬"),
        ("蒜", "蒜片", "清炒时蔬"),
        ("葱", "葱丝", "清炒时蔬"),
        ("葱", "葱白", "清炒时蔬"),
    ],
)
def test_forbidden_synonyms_filter_variants(forbidden, ingredient, kept_name):
    cards = [
        make_card("r-bad", "含忌口菜", ((ingredient, ingredient), ("生菜", "生菜"))),
        make_card("r-ok", kept_name, (("生菜", "生菜"),)),
    ]
    kept = filter_candidates(cards, make_hard(forbidden_ingredients=(forbidden,)))
    assert [card.name for card in kept] == [kept_name]


def test_onion_is_not_scallion():
    """洋葱不是葱：不能因为「不吃葱」把洋葱一起禁掉。"""
    cards = [make_card("r-onion", "洋葱炒蛋", (("洋葱", "洋葱"), ("鸡蛋", "鸡蛋")))]
    kept = filter_candidates(cards, make_hard(forbidden_ingredients=("葱",)))
    assert [card.name for card in kept] == ["洋葱炒蛋"]


# ── 肉类部位归一（2026-11-23，P0-9）──────────────────────────────────────
#
# 「不吃牛肉」仍返回「牛筋彩椒串（熟牛蹄筋）」：卡片写的是部位，
# 用户说的是肉，allergen_alias 里没有这层映射。


@pytest.mark.parametrize(
    ("forbidden", "ingredient"),
    [
        ("牛肉", "熟牛蹄筋"),
        ("牛肉", "牛腩"),
        ("牛肉", "肥牛卷"),
        ("猪肉", "猪蹄筋"),
        ("猪肉", "五花肉"),
        ("鸡肉", "鸡翅中"),
        ("鸭肉", "鸭腿肉"),
        ("羊肉", "羊排段"),
    ],
)
def test_meat_parts_are_normalized_to_animal(forbidden, ingredient):
    cards = [
        make_card("r-bad", "含肉菜", ((ingredient, ingredient), ("生菜", "生菜"))),
        make_card("r-ok", "素菜", (("生菜", "生菜"),)),
    ]
    kept = filter_candidates(cards, make_hard(forbidden_ingredients=(forbidden,)))
    assert [card.name for card in kept] == ["素菜"]


@pytest.mark.parametrize("ingredient", ["牛油果", "鸡头米", "水牛芝士", "牛肝菌"])
def test_plant_lookalikes_are_not_meat(ingredient):
    """带动物字但其实是植物/乳制品，不能因为「不吃牛肉」被误伤。"""
    cards = [make_card("r-plant", "素菜", ((ingredient, ingredient),))]
    kept = filter_candidates(cards, make_hard(forbidden_ingredients=("牛肉", "鸡肉")))
    assert [card.name for card in kept] == ["素菜"]
