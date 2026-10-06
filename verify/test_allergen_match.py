"""过敏原归一 + 匹配（共用件）的验收。

含 B3 验收标准的直接复刻：「海鲜过敏」展开后命中虾/蟹/蛤蜊；「螃蟹过敏」命中蟹。
"""

from __future__ import annotations

import json

from verify.allergen_match import (
    AllergenTables,
    allergen_hits,
    expand_allergens,
    text_hits,
)
from verify.conftest import PROJECT_ROOT, make_card

# ── 归一 + 上位展开（契约 §4.2，真实词表）────────────────────────────────


def test_expand_seafood_covers_shrimp_crab_clam(real_tables):
    atoms = set(expand_allergens(["海鲜"], real_tables))
    assert {"虾", "蟹", "蛤蜊"} <= atoms


def test_expand_alias_crab(real_tables):
    assert expand_allergens(["螃蟹"], real_tables) == ["蟹"]


def test_expand_unknown_name_is_kept(real_tables):
    assert expand_allergens(["某种稀有菌"], real_tables) == ["某种稀有菌"]


def test_expand_is_idempotent_on_atomic_names(real_tables):
    once = expand_allergens(["海鲜"], real_tables)
    assert expand_allergens(once, real_tables) == once


def test_expand_self_loop_expansion(real_tables):
    # 「豆制品」的展开结果里含「豆制品」本身：自己就是原子名，不再递归。
    atoms = set(expand_allergens(["豆制品"], real_tables))
    assert "黄豆" in atoms and "豆制品" in atoms


def test_expand_dedup_and_sorted(real_tables):
    atoms = expand_allergens(["海鲜", "螃蟹", "虾"], real_tables)
    assert atoms == sorted(set(atoms))


# ── 边界：成环与深度上限（合成词表）──────────────────────────────────────


def test_expand_cycle_is_capped_by_depth():
    tables = AllergenTables(alias={}, expansion={"甲": ("乙",), "乙": ("甲",)})
    atoms = expand_allergens(["甲"], tables)
    assert set(atoms) <= {"甲", "乙"}  # 不死循环、不抛异常


# ── 卡片匹配（精确归一匹配，不做子串）────────────────────────────────────


def test_hits_via_ingredient_alias(real_tables):
    card = make_card(ingredients=(("鲜虾仁", "虾仁"), ("盐", "盐")))
    hits = allergen_hits(card, ["海鲜"], real_tables)
    assert [(h.allergen, h.evidence, h.source) for h in hits] == [("虾", "鲜虾仁", "ingredient")]


def test_hits_via_card_allergens_field(real_tables):
    card = make_card(allergens=("螃蟹",))
    hits = allergen_hits(card, ["海鲜"], real_tables)
    assert [(h.allergen, h.source) for h in hits] == [("蟹", "card_allergens")]


def test_hits_no_substring_false_positive(real_tables):
    # 蟹味菇是菌菇不是蟹：归一后精确匹配才不会误杀（契约 §4.2 的复合词坑）。
    card = make_card(ingredients=(("蟹味菇", "蟹味菇"),))
    assert allergen_hits(card, ["螃蟹"], real_tables) == []


def test_hits_empty_allergens(real_tables):
    card = make_card(ingredients=(("鲜虾仁", "虾仁"),))
    assert allergen_hits(card, [], real_tables) == []


def test_text_hits_is_fallback_only(real_tables):
    hits = text_hits("今晚吃油焖大虾和清蒸鲈鱼", ["海鲜"], real_tables)
    assert {(h.allergen, h.source) for h in hits} == {("虾", "text"), ("鱼", "text")}


# ── 与 dialog 过渡期实现的一致性（迁移守卫，迁移完成后可删）──────────────


def test_consistency_with_dialog_temp_impl(real_tables):
    """对 50 份档案里的全部过敏表述，两份实现的展开结果必须完全一致。

    dialog/constraint/lexicon.py 的 expand_allergens 是临时第二份实现
    （该文件 TODO 注明迁移到本模块后删除）。这份一致性由本测试看住。
    """
    from dialog.constraint.lexicon import expand_allergens as dialog_expand

    profiles = json.loads(
        (PROJECT_ROOT / "data/raw/profiles_50.json").read_text(encoding="utf-8")
    )
    raw_values = sorted(
        {
            item.strip()
            for profile in profiles
            for key in ("过敏食材", "过敏原", "过敏")
            for value in (
                [profile[key]]
                if isinstance(profile.get(key), str)
                else profile.get(key) or []
            )
            if isinstance(value, str)
            for item in value.replace("、", ",").split(",")
            if item.strip() and item.strip() not in {"无", "没有", "暂无"}
        }
    )
    assert raw_values, "档案里应至少有一条过敏表述"
    for raw in raw_values:
        assert expand_allergens([raw], real_tables) == dialog_expand([raw])
