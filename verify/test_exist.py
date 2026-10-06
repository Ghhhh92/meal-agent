"""菜谱存在性校验的验收：库内 / 生成 / 未匹配 三类清单，幻觉数必须为 0。"""

from __future__ import annotations

from collections import Counter

from solver.schema import PlanSlot
from verify.conftest import make_card
from verify.exist import (
    build_index,
    check_slots_existence,
    check_text_existence,
)


def _slot(slot_id: str, dish_name: str, recipe_id: str, source: str = "library") -> PlanSlot:
    return PlanSlot(
        slot_id=slot_id,
        role="热菜",
        dish_name=dish_name,
        recipe_id=recipe_id,
        source=source,
        content_hash="deadbeef",
        servings=2,
    )


# ── 文本入口（评测侧复刻）────────────────────────────────────────────────


def test_text_finds_real_library_dish(real_index):
    report = check_text_existence("推荐秋梨膏作为下午茶。", real_index)
    assert [m.name for m in report.in_library] == ["秋梨膏"]
    assert report.ok


def test_text_longest_match_wins():
    cards = [
        make_card(dish_id="a", name="狮子头"),
        make_card(dish_id="b", name="红烧狮子头"),
    ]
    index = build_index(cards)
    report = check_text_existence("今晚做红烧狮子头。", index)
    assert [m.name for m in report.in_library] == ["红烧狮子头"]


def test_text_generated_names_classified(real_index):
    report = check_text_existence(
        "新创菜式翡翠白玉卷，另配秋梨膏。", real_index, generated_names=["翡翠白玉卷", "水晶冻"]
    )
    assert list(report.generated) == ["翡翠白玉卷"]
    assert list(report.unmatched) == ["水晶冻"]
    assert not report.ok  # 声明了生成菜却没出现在文本里


def test_text_duplicate_library_names_all_listed(real_index, real_cards):
    duplicated = next(name for name, n in Counter(c.name for c in real_cards).items() if n > 1)
    report = check_text_existence(f"来一道{duplicated}。", real_index)
    mention = next(m for m in report.in_library if m.name == duplicated)
    assert len(mention.dish_ids) > 1  # 重名 75 个：按名映射到全部 ID


# ── 槽位入口（pipeline 自检）─────────────────────────────────────────────


def test_slots_library_generated_unmatched(real_cards, real_index):
    real = real_cards[0]
    slots = [
        _slot("slot-1", real.name, real.dish_id),
        _slot("slot-2", "新创翡翠卷", "gen-1", source="generated"),
        _slot("slot-3", "幽灵菜", "r-9999"),
    ]
    report = check_slots_existence(slots, real_index)
    assert [m.name for m in report.in_library] == [real.name]
    assert list(report.generated) == ["新创翡翠卷"]
    assert list(report.unmatched) == ["幽灵菜"]
    assert report.hallucination_count == 1 and not report.ok
    assert report.issues[0].kind == "unmatched"


def test_slots_name_mismatch_is_hallucination(real_cards, real_index):
    real = real_cards[0]
    slots = [_slot("slot-1", f"假{real.name}", real.dish_id)]
    report = check_slots_existence(slots, real_index)
    assert report.issues[0].kind == "name_mismatch"
    assert report.hallucination_count == 1


def test_slots_all_clean(real_cards, real_index):
    real = real_cards[0]
    report = check_slots_existence([_slot("slot-1", real.name, real.dish_id)], real_index)
    assert report.ok
