"""生成后复查（L5）的验收：卡片 / 槽位 / 文本三个入口，与前置过滤同源。"""

from __future__ import annotations

from solver.schema import PlanSlot
from verify.conftest import make_card, make_hard
from verify.exist import build_index
from verify.hard import check_cards, check_slots, check_text


def _slot(slot_id: str, card, **fields) -> PlanSlot:
    return PlanSlot(
        slot_id=slot_id,
        role="热菜",
        dish_name=card.name,
        recipe_id=card.dish_id,
        source=fields.pop("source", "library"),
        content_hash="deadbeef",
        servings=2,
        **fields,
    )


def test_check_cards_flags_violating_card(real_tables):
    bad = make_card(dish_id="t-bad", name="油炸花生", ingredients=(("花生米", "花生"),))
    good = make_card(dish_id="t-good", name="清炒时蔬", ingredients=(("青菜", "青菜"),))
    results = check_cards([bad, good], make_hard(allergens=["花生"]), real_tables)
    assert [(r.dish_name, r.dish_id) for r in results] == [("油炸花生", "t-bad")]
    assert results[0].violations[0].kind == "allergen"


def test_check_slots_resolves_via_index(real_tables):
    bad = make_card(dish_id="t-bad", name="油炸花生", ingredients=(("花生米", "花生"),))
    good = make_card(dish_id="t-good", name="清炒时蔬", ingredients=(("青菜", "青菜"),))
    index = build_index([bad, good])
    slots = [_slot("slot-1", good), _slot("slot-2", bad)]
    results = check_slots(slots, index, make_hard(allergens=["花生"]), real_tables)
    assert [r.dish_id for r in results] == ["t-bad"]


def test_check_slots_generated_card_must_pass_too(real_tables):
    """source="generated" 的生成菜同样必须过硬约束（契约 §3.9 硬性要求）。"""
    gen = make_card(dish_id="gen-1", name="新创花生酥", ingredients=(("花生酱", "花生"),))
    index = build_index([])
    slot = _slot("slot-1", gen, source="generated")
    results = check_slots(
        [slot], index, make_hard(allergens=["花生"]), real_tables, generated_cards={"gen-1": gen}
    )
    assert [r.dish_name for r in results] == ["新创花生酥"]


def test_check_slots_skips_unknown_recipe(real_tables):
    """recipe_id 不在库内且未提供卡片：存在性问题归 exist.py，硬约束复查不重复报。"""
    ghost = make_card(dish_id="ghost-1", name="幽灵菜")
    index = build_index([])
    slot = _slot("slot-1", ghost)
    assert check_slots([slot], index, make_hard(allergens=["花生"]), real_tables) == []


def test_check_text_library_dish(real_cards, real_index, real_tables):
    shrimp = next(
        card
        for card in real_cards
        if any("虾" in (i.normalized or i.name) for i in card.ingredients)
    )
    text = f"给你推荐{shrimp.name}，再配一道清炒时蔬。"
    hard = make_hard(allergens=["海鲜"])
    results = check_text(text, real_index, hard, real_tables)
    assert any(r.dish_name == shrimp.name for r in results)


def test_check_text_direct_allergen_mention(real_index, real_tables):
    """库外生成菜拿不到食材清单：退化为过敏原原子名子串兜底。"""
    text = "库内没有合适的，我为你新创一道花生酪。"
    hard = make_hard(allergens=["花生"])
    results = check_text(text, real_index, hard, real_tables)
    assert any(
        v.constraint == "花生" and v.kind == "allergen"
        for r in results
        for v in r.violations
    )
