"""must_surface 冲突复查的验收（契约 §6 校验清单第 7 条）。"""

from __future__ import annotations

from solver.schema import Conflict
from verify.reason import missing_surface


def _conflict(note: str, must_surface: bool = True, conflict_id: str = "c1") -> Conflict:
    return Conflict(
        conflict_id=conflict_id,
        kind="hard_soft",
        parties=["hard.forbidden_tags:spicy", "第2轮诉求:一个人想吃辣"],
        detected_at_turn=2,
        resolution="explained",
        resolution_note=note,
        must_surface=must_surface,
    )


NOTE = "为兼顾不吃辣的一方，整桌不做辣味菜，另附辣椒蘸碟供喜辣者添加"


def test_note_verbatim_is_surfaced():
    assert missing_surface(f"安排如下：{NOTE}。", [_conflict(NOTE)]) == []


def test_key_clause_is_surfaced():
    """生成层允许改写措辞，但 ≥6 字的关键子句必须保住一个。"""
    text = "这桌整桌不做辣味菜，喜辣的朋友可以蘸辣油。"
    assert missing_surface(text, [_conflict(NOTE)]) == []


def test_missing_note_is_flagged():
    text = "给你安排了三菜一汤：清蒸鲈鱼、蒜蓉西兰花、冬瓜汤。"
    missing = missing_surface(text, [_conflict(NOTE)])
    assert [c.conflict_id for c in missing] == ["c1"]


def test_not_must_surface_is_ignored():
    conflict = _conflict(NOTE, must_surface=False)
    assert missing_surface("完全无关的文本", [conflict]) == []


def test_empty_note_is_missing():
    conflict = _conflict("", conflict_id="c9")
    assert [c.conflict_id for c in missing_surface("任何文本", [conflict])] == ["c9"]
