"""评分输出格式的验收：四项检查合成一份报告，口径 = 回归流水线通过线。"""

from __future__ import annotations

from solver.schema import Conflict, PlanSlot
from verify.conftest import make_card, make_hard
from verify.exist import build_index
from verify.report import score_plan


def _slot(slot_id: str, card, source: str = "library") -> PlanSlot:
    return PlanSlot(
        slot_id=slot_id,
        role="热菜",
        dish_name=card.name,
        recipe_id=card.dish_id,
        source=source,
        content_hash="deadbeef",
        servings=2,
    )


def _conflict() -> Conflict:
    return Conflict(
        conflict_id="c1",
        kind="hard_soft",
        parties=["hard.forbidden_tags:spicy", "第2轮诉求:想吃辣"],
        detected_at_turn=2,
        resolution="explained",
        resolution_note="为兼顾不吃辣的一方，整桌不做辣味菜",
        must_surface=True,
    )


def test_clean_plan_passes(real_cards, real_index, real_tables):
    card = next(c for c in real_cards if not c.allergens)
    report = score_plan([_slot("slot-1", card)], real_index, make_hard(), tables=real_tables)
    assert report.passed
    assert report.penalty == 0
    data = report.to_dict()
    assert data["hard"]["violation_count"] == 0
    assert data["existence"]["hallucination_count"] == 0
    assert set(data) == {"passed", "hard", "existence", "nutrition", "surface"}


def test_violating_plan_penalty(real_tables):
    bad = make_card(dish_id="t-bad", name="油炸花生", ingredients=(("花生米", "花生"),))
    good = make_card(dish_id="t-good", name="清炒时蔬", ingredients=(("青菜", "青菜"),))
    index = build_index([bad, good])
    hard = make_hard(allergens=["花生"])
    report = score_plan(
        [_slot("slot-1", good), _slot("slot-2", bad)], index, hard, tables=real_tables
    )
    assert not report.passed
    assert report.hard_violation_count == 1
    assert report.penalty == 5  # 每违反一处扣 5 分
    assert report.to_dict()["hard"]["violations"][0]["dish_name"] == "油炸花生"


def test_ghost_recipe_fails_existence(real_tables):
    good = make_card(dish_id="t-good", name="清炒时蔬", ingredients=(("青菜", "青菜"),))
    ghost = make_card(dish_id="ghost", name="幽灵菜")
    index = build_index([good])
    report = score_plan(
        [_slot("slot-1", good), _slot("slot-2", ghost)], index, make_hard(), tables=real_tables
    )
    assert not report.passed
    assert report.to_dict()["existence"]["unmatched"] == ["幽灵菜"]


def test_generated_recipe_checked_and_listed(real_tables):
    gen = make_card(dish_id="gen-1", name="新创翡翠卷", ingredients=(("青菜", "青菜"),))
    index = build_index([])
    report = score_plan(
        [_slot("slot-1", gen, source="generated")],
        index,
        make_hard(),
        generated_cards={"gen-1": gen},
        tables=real_tables,
    )
    assert report.passed
    assert report.to_dict()["existence"]["generated"] == ["新创翡翠卷"]


def test_missing_surface_recorded_but_not_blocking(real_tables):
    good = make_card(dish_id="t-good", name="清炒时蔬", ingredients=(("青菜", "青菜"),))
    index = build_index([good])
    report = score_plan(
        [_slot("slot-1", good)],
        index,
        make_hard(),
        text="给你安排了清炒时蔬。",
        conflicts=[_conflict()],
        tables=real_tables,
    )
    assert report.passed  # surface 遗漏是参考项，不阻断 passed
    assert report.to_dict()["surface"]["missing"] == ["c1"]
