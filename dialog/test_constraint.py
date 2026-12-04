"""dialog/constraint 单测。词典和档案读仓库里的真实数据；接 reflow 的部分候选用假数据注入。"""

import dataclasses
import json

import pytest

from dialog import constraint, patch
from solver.schema import (
    ConstraintStack,
    Ingredient,
    PlanSlot,
    PlanVersion,
    RecipeCard,
    ScoredRecipe,
)

NOW = "2026-10-02T12:00:00+08:00"
LATER = "2026-10-02T12:05:00+08:00"
CASES = {
    c["id"]: c["user_messages"]
    for c in json.loads(
        (constraint.DATA_ROOT / "raw" / "dialogue_cases_20.json").read_text(encoding="utf-8")
    )
}
# 2026-10-09：红线②词表补全，「海鲜」展开原子由 10 个增至 13 个
# （新增「海参」「螺」，以及「咸鱼」—— 后者独立成原子而非并入「鱼」，
#  否则 allergen_alias 的「咸鱼→鱼」会连带把 clinical_map「高血压」的忌口词
#  「咸鱼」泛化成「鱼」，令高血压用户被禁掉所有鱼类菜品）。
SEAFOOD = sorted(
    ["虾", "蟹", "蛤蜊", "牡蛎", "扇贝", "鲍鱼", "鱿鱼", "章鱼", "墨鱼", "鱼", "海参", "螺", "咸鱼"]
)


def _start(profile_id=None, data=None):
    return constraint.initial_stack(
        profile_id, session_id="s-constraint", trace_id="t-constraint", now=NOW, data=data
    )


def _run(messages, profile_id=None, data=None):
    """逐轮跑一段对话，返回每轮合并后的栈。"""
    stack = _start(profile_id, data)
    stacks = []
    for turn, message in enumerate(messages, start=1):
        stack = constraint.update(stack, message, turn=turn, now=NOW, data=data)
        stacks.append(stack)
    return stacks


_AUDIT_FIELDS = {"allergen_source", "clinical_source", "taste_source"}


def _changes(stack):
    """和默认值不同的业务字段。三个审计用的来源字段单独断言，这里不看。"""
    default = ConstraintStack(meta=stack.meta)
    out = {}
    for section in ("hard", "soft", "structure", "time_budget", "inventory", "shared"):
        mine = getattr(stack, section).model_dump()
        base = getattr(default, section).model_dump()
        for name, value in mine.items():
            if value != base[name] and name not in _AUDIT_FIELDS:
                out[f"{section}.{name}"] = value
    return out


# 按键合并的字典字段，每个键都要有来源；其余字段有字段级或元素级来源即可。
_PER_KEY = {"hard.clinical", "soft.taste", "soft.cuisine_pref"}


def _uncovered(stack):
    """契约 R5 / §6 第 8 条：非默认字段都要有来源。people_source 本身就是来源，不查。"""
    keys = set(stack.provenance)
    missing = []
    for path, value in _changes(stack).items():
        if path in ("hard.locked", "structure.people_source"):
            continue
        wanted = [f"{path}.{k}" for k in value] if path in _PER_KEY else [path]
        missing += [w for w in wanted if not any(k == w or k.startswith(w + ".") for k in keys)]
    return missing


# ── 20 组官方用例逐轮断言 ────────────────────────────────────────────────

SPICY_BOTH_SIDES = "为兼顾不吃辣的一方，整桌不做辣味菜，另附辣椒蘸碟供喜辣者添加"
FROM_PHRASE = "from_phrase"

# 每轮合并后的完整非默认字段（累计值），不含 *_source。
EXPECTED = {
    1: [{"structure.meal_slot": "晚餐"}],
    2: [{"structure.meal_slot": "早餐", "soft.difficulty_pref": 2}],
    3: [{"structure.meal_slot": "午餐", "soft.taste": {"light": 0.6}}],
    4: [
        {
            "structure.meal_slot": "晚餐",
            "structure.people": 2,
            "soft.texture": ["清淡易消化"],
        }
    ],
    5: [{"structure.meal_slot": "午餐", "structure.service_style": "便当"}],
    6: [{"structure.meal_slot": "晚餐", "time_budget.max_minutes": 30}],
    7: [{"inventory.available": ["番茄", "鸡蛋", "土豆"], "inventory.strict": True}],
    8: [
        {
            "structure.meal_slot": "晚餐",
            "soft.taste": {"light": 0.5},
            "inventory.must_use": ["面条"],
        }
    ],
    9: [{"structure.formality": 4, "time_budget.max_difficulty": 3}],
    10: [
        {
            "structure.meal_slot": "夜宵",
            "structure.cold_hot_ratio": {"target": "0:1", "tolerance": 0},
        }
    ],
    11: [{"structure.meal_slot": "晚餐", "structure.people": 4}],
    12: [
        {
            "structure.role_plan": {"热菜": 4, "汤羹": 1},
            "structure.dish_count": 5,
            "soft.efficacy": ["均衡营养"],
        }
    ],
    13: [{"soft.efficacy": ["暖胃"]}],
    14: [
        {
            "structure.role_plan": {"热菜": 4, "汤羹": 1},
            "structure.dish_count": 5,
            "soft.efficacy": ["均衡营养"],
            "hard.forbidden_tags": ["spicy"],
            "soft.taste": {"spicy": -1.0},
            "soft.texture": ["软烂"],
            # 提到小孩和老人，没说人数：按成员数 + 1 估，people_source 仍是 inferred_default。
            "structure.people": 3,
            "structure.audience_members": [
                {"role": "小孩", "constraints": ["不辣"], "source_turn": 1},
                {"role": "老人", "constraints": ["软烂"], "source_turn": 1},
            ],
        }
    ],
    15: [
        {"structure.meal_slot": "晚餐"},
        {
            "structure.meal_slot": "晚餐",
            "hard.forbidden_tags": ["spicy"],
            "soft.taste": {"spicy": -1.0, "light": 0.8},
        },
    ],
    16: [
        {"structure.meal_slot": "午餐"},
        {"structure.meal_slot": "午餐", "structure.people": 2, "soft.efficacy": ["减脂"]},
    ],
    17: [
        {"structure.meal_slot": "早餐"},
        {
            "structure.meal_slot": "早餐",
            "soft.taste": {"sweet": -0.8},
            "time_budget.max_minutes": 10,
        },
    ],
    18: [
        {"structure.service_style": "宴请", "structure.people": 4},
        {
            "structure.service_style": "宴请",
            "structure.people": 6,
            "structure.formality": 4,
            "time_budget.max_difficulty": 3,
        },
    ],
    19: [
        {"structure.meal_slot": "晚餐"},
        {"structure.meal_slot": "晚餐", "soft.efficacy": ["补气血"]},
        # 「家常」就是 service_style 的默认值，非默认的只有正式度。
        {"structure.meal_slot": "晚餐", "soft.efficacy": ["补气血"], "structure.formality": 2},
    ],
    20: [
        {"structure.meal_slot": "晚餐", "structure.people": 2},
        {
            "structure.meal_slot": "晚餐",
            "structure.people": 2,
            "hard.forbidden_tags": ["spicy"],
            "soft.taste": {"spicy": -1.0},
        },
        {
            "structure.meal_slot": "晚餐",
            "structure.people": 2,
            "hard.forbidden_tags": ["spicy"],
            "soft.taste": {"spicy": -1.0},
            "shared.prefer_shared_ingredients": True,
            "shared.main_protein_hint": ["鱼", "鸡翅"],
        },
        {
            "structure.meal_slot": "晚餐",
            "structure.people": 2,
            "hard.forbidden_tags": ["spicy"],
            "soft.taste": {"spicy": -1.0},
            "shared.prefer_shared_ingredients": True,
            "shared.main_protein_hint": ["鱼", "鸡翅"],
            "time_budget.max_minutes": 45,
            "time_budget.max_difficulty": 3,
        },
    ],
}
for _turns in EXPECTED.values():
    for _expected in _turns:
        # 人数从「两个人」「一家四口」「六个人」这类说法得到时 people_source 都是 from_phrase。
        # 「几个人」先按 4 人、id14 按成员数估，people_source 是默认值 inferred_default。
        if "structure.people" in _expected and _expected not in (EXPECTED[18][0], EXPECTED[14][0]):
            _expected.setdefault("structure.people_source", FROM_PHRASE)

# 听不懂的分句：原话留在 provenance 里，不丢。键是 (用例, 轮次)。
UNRESOLVED = {
    (3, 1): "有没有那种适合夏天的搭配",
    (6, 1): "我今天下班会比较晚",
    (8, 1): "再帮我配个别太抢味的小菜",
    (10, 1): "晚上有点饿",
    (13, 1): "今天状态不太好",
    (19, 2): "最近没什么精神",
}


def test_every_case_is_covered():
    assert set(EXPECTED) == set(CASES)
    assert all(len(EXPECTED[i]) == len(CASES[i]) for i in CASES)


@pytest.mark.parametrize("case_id", sorted(CASES))
def test_dialogue_case_turn_by_turn(case_id):
    stacks = _run(CASES[case_id])
    for turn, (stack, expected) in enumerate(zip(stacks, EXPECTED[case_id], strict=True), 1):
        assert stack.meta.turn == turn
        assert stack.meta.created_at == NOW
        assert _changes(stack) == expected, f"id{case_id} 第{turn}轮"
        assert _uncovered(stack) == [], f"id{case_id} 第{turn}轮"
        unresolved = stack.provenance.get(f"unresolved.{turn}")
        assert (unresolved.utterance if unresolved else None) == UNRESOLVED.get((case_id, turn))
        # 只有 id20 第 2 轮有冲突。
        expected_conflicts = 1 if (case_id == 20 and turn >= 2) else 0
        assert len(stack.conflicts) == expected_conflicts
        # 合并后的栈仍能通过 solver 的严格模型。
        ConstraintStack.model_validate(stack.model_dump())


def test_case15_second_turn_sources():
    """「别做辣的，口味清淡一点」：不吃辣进 hard，两个口味维度都记第 2 轮原话。"""
    _, second = _run(CASES[15])
    assert second.soft.taste_source == {
        "spicy": "-1.0 ← 第2轮'别做辣的'",
        "light": "0.8 ← 第2轮'口味清淡一点'",
    }
    assert second.provenance["hard.forbidden_tags.spicy"].model_dump() == {
        "turn": 2,
        "utterance": "别做辣的",
        "via": "rule:忌口抽取",
    }
    # 第 1 轮的餐次来源不被第 2 轮覆盖。
    assert second.provenance["structure.meal_slot"].turn == 1


def test_case16_people_and_efficacy_sources():
    _, second = _run(CASES[16])
    assert second.provenance["structure.people"].model_dump() == {
        "turn": 2,
        "utterance": "两个人吃",
        "via": "rule:人数抽取",
    }
    assert second.provenance["soft.efficacy.减脂"].utterance == "最近在减脂"


def test_case17_time_and_sweet():
    _, second = _run(CASES[17])
    assert second.provenance["time_budget.max_minutes"].utterance == "最好十分钟左右就能弄好"
    assert second.soft.taste_source == {"sweet": "-0.8 ← 第2轮'别太甜'"}


def test_case18_people_estimate_is_replaced_by_explicit_number():
    first, second = _run(CASES[18])
    assert first.structure.people_source == "inferred_default"
    assert first.provenance["structure.people"].via == "rule:人数估计"
    assert second.structure.people_source == "from_phrase"
    assert second.provenance["structure.people"].model_dump() == {
        "turn": 2,
        "utterance": "大概六个人",
        "via": "rule:人数抽取",
    }
    assert second.provenance["time_budget.max_difficulty"].utterance == "但别整得太难做"


def test_case19_unresolved_clause_does_not_block():
    _, second, third = _run(CASES[19])
    assert second.provenance["unresolved.2"].model_dump() == {
        "turn": 2,
        "utterance": "最近没什么精神",
        "via": "unresolved",
    }
    # 第 3 轮照常推进，上一轮没听懂的原话还在。
    assert third.meta.turn == 3
    assert "unresolved.2" in third.provenance
    assert third.provenance["structure.service_style"].utterance == "家常一点"


def test_case20_matches_contract_example():
    """契约 §7.1：一人要辣一人不吃辣 → hard_soft，保留 hard、牺牲 soft、必须 surface。"""
    first, second, third, fourth = _run(CASES[20])

    assert first.provenance["structure.people"].model_dump() == {
        "turn": 1,
        "utterance": "给我想一顿两个人的晚饭",
        "via": "rule:人数抽取",
    }
    assert second.soft.taste_source == {"spicy": "-1.0 ← 第2轮'一个人一点辣都不想碰'"}
    (conflict,) = second.conflicts
    assert conflict.model_dump() == {
        "conflict_id": "c1",
        "kind": "hard_soft",
        "parties": ["hard.forbidden_tags:spicy", "第2轮诉求:一个人想吃辣"],
        "detected_at_turn": 2,
        "resolution": "explained",
        "resolution_note": SPICY_BOTH_SIDES,
        "must_surface": True,
    }
    assert third.provenance["shared.main_protein_hint"].utterance == "主菜可以考虑鱼或者鸡翅"
    assert third.provenance["shared.prefer_shared_ingredients"].turn == 3
    assert fourth.provenance["time_budget.max_minutes"].utterance == "然后整体别超过45分钟"
    # 冲突只记一次，后面几轮不重复追加。
    assert [c.conflict_id for c in fourth.conflicts] == ["c1"]


def test_case20_with_profile_3():
    """契约 §7.1 用的是 3 号档案：档案的硬约束一路保留，本轮条件叠加上去。"""
    *_, fourth = _run(CASES[20], profile_id=3)
    assert fourth.hard.allergens == ["花生"]
    assert fourth.hard.clinical == {"sodium": "strict_low", "sugar": "low"}
    assert fourth.hard.forbidden_tags == ["spicy"]
    assert fourth.soft.taste == {"light": 0.8, "spicy": -1.0}
    assert fourth.soft.efficacy == ["降血压", "控糖", "护心"]
    assert [c.kind for c in fourth.conflicts] == ["hard_soft"]


def test_case20_with_seafood_allergy_drops_fish_hint():
    """1 号档案海鲜过敏、偏辣：主菜里的鱼被去掉；辣只记一条硬软冲突，不再重复记软软冲突。"""
    _, second, third, _ = _run(CASES[20], profile_id=1)
    assert [c.kind for c in second.conflicts] == ["hard_soft"]
    assert second.soft.taste["spicy"] == -1.0

    assert third.shared.main_protein_hint == ["鸡翅"]
    assert third.conflicts[-1].model_dump(include={"kind", "parties", "detected_at_turn"}) == {
        "kind": "hard_soft",
        "parties": ["hard.allergens:鱼", "shared.main_protein_hint:鱼"],
        "detected_at_turn": 3,
    }


# ── 初始栈：档案 → hard ──────────────────────────────────────────────────


def test_initial_stack_from_profile_3():
    stack = _start(3)
    assert stack.meta.turn == 1 and stack.meta.source_mode == "explicit"
    assert stack.profile_ref.model_dump() == {
        "profile_id": 3,
        "bound": True,
        "fallback_used": False,
        "raw_fields_seen": [
            "性别",
            "年龄",
            "劳动强度",
            "特殊人群",
            "孕周期",
            "口味偏好",
            "过敏食材",
            "健康需求",
            "身高_cm",
            "体重_kg",
            "BMI",
            "体检指标",
        ],
    }
    # 2026-10-06：clinical_map 的高血压/高血糖已填 forbidden_ingredients，它们会并入 hard
    # （故 clinical_source 见下），这里动态取期望，顺序 = 合并顺序（先高血压、后高血糖）。
    clinical = constraint.load_data().clinical_map
    assert stack.hard.model_dump() == {
        "allergens": ["花生"],
        "allergen_source": ["花生"],
        "forbidden_ingredients": [
            *clinical["高血压"].forbidden_ingredients,
            *clinical["高血糖"].forbidden_ingredients,
        ],
        "forbidden_tags": [],
        "clinical": {"sodium": "strict_low", "sugar": "low"},
        "clinical_source": {"sodium": "特殊人群:高血压", "sugar": "特殊人群:高血糖"},
        "religious": [],
        "locked": False,
    }
    assert stack.soft.taste_source == {"light": "0.8 ← profile.口味偏好:清淡"}
    assert stack.provenance["hard.allergens.花生"].model_dump() == {
        "turn": 1,
        "utterance": None,
        "via": "profile.过敏食材",
    }
    assert stack.provenance["hard.clinical.sodium"].via == "clinical_map:高血压"
    assert _uncovered(stack) == []
    assert stack.conflicts == []


def test_seafood_allergy_is_expanded():
    stack = _start(1)
    assert stack.hard.allergens == SEAFOOD
    assert stack.hard.allergen_source == ["海鲜"]


@pytest.mark.parametrize("profile_id", [None, 0, 51, 999, True, "3", 3.0])
def test_invalid_profile_falls_back(profile_id):
    stack = _start(profile_id)
    assert stack.profile_ref.model_dump() == {
        "profile_id": None,
        "bound": False,
        "fallback_used": True,
        "raw_fields_seen": [],
    }
    assert stack.hard.allergens == [] and stack.hard.clinical == {}
    assert stack.provenance == {}


def _data_with(profile, **lexicons):
    return dataclasses.replace(constraint.load_data(), profiles={7: profile}, **lexicons)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 同义归一后去重：档案里「螃蟹」「蟹」并存。
        (["螃蟹", "蟹"], ["蟹"]),
        # 坚果覆盖花生和配料未细分的混合坚果，重复声明花生仍只出现一次。
        (["坚果", "花生"], ["坚果", "杏仁", "开心果", "松子", "核桃", "腰果", "花生", "榛子"]),
        # 词典里没有的过敏原原样保留，不丢。
        (["芝麻", "虾仁"], ["芝麻", "虾"]),
    ],
)
def test_allergens_are_normalized_expanded_and_sorted(raw, expected):
    stack = _start(7, _data_with({"id": 7, "过敏食材": raw}))
    assert stack.hard.allergens == sorted(expected)
    assert stack.hard.allergen_source == raw


def test_douzhapin_expands_to_itself_without_recursion():
    """「豆制品」展开后包含自己，且不会无限展开。

    2026-11-20 词表扩容后不再逐项比对字面列表（原来只断言 ['豆制品','黄豆']，
    而那时豆腐/千张/腐竹根本进不来），改为断言包含关系 + 去重。
    """
    stack = _start(7, _data_with({"id": 7, "过敏食材": ["豆制品"]}))
    assert {"豆制品", "黄豆"} <= set(stack.hard.allergens)
    assert len(stack.hard.allergens) == len(set(stack.hard.allergens))


def test_allergen_rules_come_from_lexicon_files():
    """换一份词典，结果跟着词典走：代码里没有写死展开表。"""
    data = _data_with(
        {"id": 7, "过敏食材": ["海鲜", "A"]},
        allergen_alias={"海鲜": "海鲜"},
        allergen_expansion={"海鲜": ("虾",), "A": ("B",), "B": ("A",)},
    )
    # 海鲜只展开成词典里的「虾」；A ↔ B 成环，展开 3 层后停在 B。
    assert _start(7, data).hard.allergens == ["B", "虾"]


def test_profile_field_aliases_and_string_values():
    """评测集字段名可能和样例不同：「慢性疾病」「过敏原」「忌口」也认，字符串值按顿号拆开。"""
    data = _data_with({"id": 7, "慢性疾病": "高尿酸", "过敏原": "花生、虾", "忌口": ["香菜"]})
    stack = _start(7, data)
    assert stack.hard.allergens == ["花生", "虾"]
    # 2026-10-06：档案「慢性疾病:高尿酸」→ clinical_map 的禁忌食材并入 hard。
    # 「干贝 / 蚝油」会被同义归一到「扇贝 / 牡蛎」后去重，故这里列合并后的实际值。
    assert stack.hard.forbidden_ingredients == [
        "香菜",
        "虾", "蟹", "牡蛎", "蛤蜊", "扇贝", "鲍鱼", "鱿鱼", "章鱼", "墨鱼",
        "猪肝", "猪肚", "猪腰", "肥肠", "鸡肝", "鸭肝", "牛肚",
        "高汤", "浓汤", "浓汤宝", "肉汤", "排骨汤", "啤酒",
        "香菇", "干香菇", "鲜香菇", "水发香菇", "芦笋", "黄豆芽", "绿豆芽",
    ]
    assert stack.hard.clinical == {"purine": "low"}
    assert stack.hard.clinical_source == {"purine": "慢性疾病:高尿酸"}
    assert stack.profile_ref.raw_fields_seen == ["慢性疾病", "过敏原", "忌口"]
    assert stack.provenance["hard.forbidden_ingredients.香菜"].via == "profile.忌口"


# ── 合并规则 ─────────────────────────────────────────────────────────────


def test_hard_constraints_only_grow():
    """R2：后面想吃辣也不能撤掉不吃辣；冲突说清楚。"""
    first = constraint.update(_start(), "别做辣的", turn=1, now=NOW)
    second = constraint.update(first, "其实我想吃辣", turn=2, now=LATER)

    assert second.hard.forbidden_tags == ["spicy"]
    assert second.soft.taste == {"spicy": -1.0}
    (conflict,) = second.conflicts
    assert conflict.kind == "hard_soft" and conflict.must_surface
    assert (
        conflict.resolution_note
        == "已记下「不辣」的要求，这次仍按不辣安排，没有采用「其实我想吃辣」。"
    )


def test_allergies_and_dislikes_from_conversation_accumulate():
    first = constraint.update(_start(3), "我对虾过敏，也不吃香菜", turn=1, now=NOW)
    second = constraint.update(first, "小孩海鲜过敏", turn=2, now=LATER)

    assert first.hard.allergens == ["花生", "虾"]
    assert first.hard.allergen_source == ["花生", "虾"]
    # 2026-10-06：档案 3（高血压 + 高血糖）的 clinical 禁忌食材会并入 hard，故不再是空表。
    clinical = constraint.load_data().clinical_map
    assert first.hard.forbidden_ingredients == [
        *clinical["高血压"].forbidden_ingredients,
        *clinical["高血糖"].forbidden_ingredients,
        "香菜",
    ]
    assert first.provenance["hard.allergens.虾"].model_dump() == {
        "turn": 1,
        "utterance": "我对虾过敏",
        "via": "rule:过敏抽取",
    }
    assert second.hard.allergens == sorted({"花生", *SEAFOOD})
    assert second.hard.allergen_source == ["花生", "虾", "海鲜"]
    # 「虾」的来源仍是第 1 轮：硬约束保留最早的来源。
    assert second.provenance["hard.allergens.虾"].turn == 1
    assert second.structure.audience_members[0].model_dump() == {
        "role": "小孩",
        "constraints": ["海鲜过敏"],
        "source_turn": 2,
    }


def test_soft_preference_latest_wins_and_is_surfaced():
    first = constraint.update(_start(), "别太甜", turn=1, now=NOW)
    second = constraint.update(first, "想吃甜一点的", turn=2, now=LATER)

    assert second.soft.taste == {"sweet": 0.6}
    assert second.soft.taste_source == {"sweet": "0.6 ← 第2轮'想吃甜一点的'"}
    (conflict,) = second.conflicts
    assert (conflict.kind, conflict.resolution) == ("soft_soft", "auto_resolved_latest_wins")
    assert conflict.parties == ["soft.taste.sweet:-0.8", "第2轮诉求:想吃甜一点的"]


def test_wanting_spicy_overrides_light_profile():
    """3 号档案口味清淡，本轮想吃辣：要辣和清淡不能同时成立，按最新一轮。"""
    stack = constraint.update(_start(3), "今天想吃辣的", turn=1, now=NOW)
    assert stack.soft.taste == {"spicy": 0.8}
    assert "soft.taste.light" not in stack.provenance
    (conflict,) = stack.conflicts
    assert (conflict.kind, conflict.resolution) == ("soft_soft", "auto_resolved_latest_wins")
    assert conflict.resolution_note == "按最新要求吃辣，不再按清淡安排。"


def test_two_people_opposite_soft_preferences_favour_the_avoiding_side():
    stack = constraint.update(_start(), "老公爱吃甜，我不喜欢太甜", turn=1, now=NOW)
    assert stack.soft.taste == {"sweet": -0.8}
    (conflict,) = stack.conflicts
    assert (conflict.kind, conflict.resolution) == ("soft_soft", "explained")


def test_clinical_never_relaxes_or_flips():
    """§6.1：同方向加强才接受；反向要求保留原值，记 hard_hard 交给用户裁决。"""
    data = constraint.load_data()
    data = dataclasses.replace(
        data,
        clinical_map={
            **data.clinical_map,
            "低血压": constraint.GroupRule(clinical={"sodium": "high"}),
            "控盐": constraint.GroupRule(clinical={"sodium": "low"}),
        },
    )
    weaker = constraint.update(_start(3, data), "我在控盐", turn=1, now=NOW, data=data)
    assert weaker.hard.clinical["sodium"] == "strict_low"
    assert weaker.conflicts[-1].kind == "hard_hard"

    flipped = constraint.update(_start(3, data), "我其实是低血压", turn=1, now=NOW, data=data)
    assert flipped.hard.clinical["sodium"] == "strict_low"
    (conflict,) = flipped.conflicts
    assert conflict.model_dump(include={"kind", "parties", "resolution"}) == {
        "kind": "hard_hard",
        "parties": ["hard.clinical.sodium:strict_low", "第1轮:我其实是低血压:high"],
        "resolution": "explained",
    }

    stronger = constraint.update(_start(None, data), "我在控盐", turn=1, now=NOW, data=data)
    stronger = constraint.update(stronger, "我有高血压", turn=2, now=LATER, data=data)
    assert stronger.hard.clinical == {"sodium": "strict_low"}
    assert stronger.conflicts == []


@pytest.mark.parametrize(
    ("utterance", "expected"),
    [
        ("不要香菜和葱", ["香菜", "葱"]),
        ("别加葱花", ["葱"]),
        ("不要放香菜", ["香菜"]),
        # 菜名不进忌口：否定方案里的菜归 router 记 exclusion，回溯还能撤销。
        ("不要红烧肉", []),
        # 「不要太甜」是口味，不是食材。
        ("不要太甜", []),
    ],
)
def test_dont_want_only_counts_known_ingredients(utterance, expected):
    stack = constraint.update(_start(), utterance, turn=1, now=NOW)
    assert stack.hard.forbidden_ingredients == expected
    for name in expected:
        assert stack.provenance[f"hard.forbidden_ingredients.{name}"].via == "rule:忌口抽取"


def test_meat_veg_soup_sets_role_plan_and_ratio():
    stack = constraint.update(_start(), "晚上来个一荤一素一汤", turn=1, now=NOW)
    assert stack.structure.role_plan == {"热菜": 2, "汤羹": 1}
    assert stack.structure.dish_count == 3
    assert stack.structure.meat_veg_ratio.model_dump() == {"target": "1:1", "tolerance": 0}
    assert stack.provenance["structure.meat_veg_ratio"].utterance == "晚上来个一荤一素一汤"


@pytest.mark.parametrize("utterance", ["想吃面包", "家里只剩面粉了"])
def test_bread_and_flour_are_not_noodles(utterance):
    stack = constraint.update(_start(), utterance, turn=1, now=NOW)
    assert stack.inventory.must_use == []


def test_people_estimate_from_members():
    estimated = constraint.update(_start(), "爸爸妈妈都不吃辣", turn=1, now=NOW)
    assert estimated.structure.people == 3
    assert estimated.provenance["structure.people"].via == "rule:人数估计(成员数+1)"
    assert "unresolved.1" not in estimated.provenance

    # 后面说了具体人数就以用户为准。
    explicit = constraint.update(estimated, "其实就两个人", turn=2, now=LATER)
    assert (explicit.structure.people, explicit.structure.people_source) == (2, "from_phrase")
    # 说过具体人数之后再提到成员，不再估。
    later = constraint.update(explicit, "老人牙口不好", turn=3, now=LATER)
    assert later.structure.people == 2


def test_group_rule_can_forbid_tags():
    """孕产人群的数据待 B、C 定；词典一旦写了 forbidden_tags，档案和对话都会生效。"""
    data = constraint.load_data()
    rule = constraint.GroupRule(forbidden_tags=("alcohol", "raw"))
    data = dataclasses.replace(data, clinical_map={**data.clinical_map, "孕妇": rule})

    from_profile = _start(2, data)  # 2 号档案是孕妇
    assert from_profile.hard.forbidden_tags == ["alcohol", "raw"]
    assert from_profile.provenance["hard.forbidden_tags.raw"].via == "clinical_map:孕妇"

    from_talk = constraint.update(_start(None, data), "我老婆是孕妇", turn=1, now=NOW, data=data)
    assert from_talk.hard.forbidden_tags == ["alcohol", "raw"]
    assert from_talk.structure.audience_members[0].constraints == ["孕妇"]


def test_unmapped_group_is_kept_as_unresolved():
    """孕妇等人群的临床映射待专业核对（契约 §8），先不臆造约束，但原话不丢。"""
    stack = constraint.update(_start(), "我老婆是孕妇", turn=1, now=NOW)
    assert stack.hard.clinical == {}
    assert stack.provenance["unresolved.1"].utterance == "我老婆是孕妇"


@pytest.mark.parametrize("utterance", ["", "   ", "嗯", None, 42, "阿巴阿巴"])
def test_anything_is_accepted_without_blocking(utterance):
    stack = constraint.update(_start(), utterance, turn=1, now=NOW)
    assert stack.meta.turn == 1
    ConstraintStack.model_validate(stack.model_dump())


def test_merge_is_pure():
    before = _run(CASES[20][:2], profile_id=3)[-1]
    snapshot = before.model_dump()
    after = constraint.update(before, CASES[20][2], turn=3, now=LATER)

    assert before.model_dump() == snapshot
    assert after is not before
    assert after.meta.turn == 3 and after.meta.updated_at == LATER
    assert after.meta.created_at == NOW


def test_turn_cannot_go_backwards():
    stack = _run(CASES[15])[-1]
    with pytest.raises(ValueError):
        constraint.update(stack, "清淡点", turn=1, now=NOW)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("对了我花生和鸡蛋过敏", ["花生", "鸡蛋"]),
        ("还有我对虾过敏", ["虾"]),
        ("另外我老婆对芒果过敏", ["芒果"]),
        ("哦我对牛奶过敏", ["牛奶"]),
        ("刚想起来我对虾过敏", ["虾"]),
    ],
)
def test_allergy_drops_leading_filler_words(message, expected):
    """句首口头语不能带进过敏原：「还有我对虾」匹配不上任何菜，过敏原就等于丢了。"""
    stack = constraint.update(_start(), message, turn=1, now=NOW)
    assert set(expected) <= set(stack.hard.allergens)
    assert not any("我" in raw for raw in stack.hard.allergen_source)


@pytest.mark.parametrize(
    ("message", "dish_count", "role_plan"),
    [
        ("再加一道菜", 4, {}),
        ("再来一个菜", 4, {}),
        ("加两个菜", 5, {}),
        ("少一道菜", 2, {}),
        ("加个汤", 4, {"热菜": 2, "汤羹": 2}),
    ],
)
def test_dish_count_changes_are_relative_to_current_plan(message, dish_count, role_plan):
    """「再加一道菜」是在 3 道上加 1，不是改成 1 道。"""
    stack = _with_plan(_start(), [("热菜", "r1"), ("热菜", "r4"), ("汤羹", "r3")])
    after = constraint.update(stack, message, turn=2, now=NOW)
    assert after.structure.dish_count == dish_count
    assert after.structure.role_plan == role_plan
    assert "unresolved.2" not in after.provenance


def test_adding_soup_fills_a_soup_slot():
    stack = _with_plan(_start(), [("热菜", "r1"), ("热菜", "r4"), ("汤羹", "r3")])
    after = constraint.update(stack, "加个汤", turn=2, now=NOW)
    result = patch.reflow(stack, after, SOURCES)
    assert _names(result) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤", "冬瓜虾仁汤"]
    assert result.plan.slots[-1].role == "汤羹"


def test_changed_head_count_is_not_unresolved():
    stack = constraint.update(_start(), "改成四个人", turn=1, now=NOW)
    assert stack.structure.people == 4
    assert "unresolved.1" not in stack.provenance


def test_routed_utterance_is_not_unresolved():
    stack = constraint.update(_start(), "把清蒸鲈鱼换掉", turn=1, now=NOW, routed=True)
    assert "unresolved.1" not in stack.provenance


def test_extract_does_not_mistake_one_person_for_head_count():
    found = constraint.extract("一个人想吃辣，一个人一点辣都不想碰。").found
    assert all(f.path != "structure.people" for f in found)
    assert {f.path for f in found} == {"soft.taste.spicy", "hard.forbidden_tags"}
    assert all(f.someone for f in found)


# ── 接上 reflow：约束追加后只换受影响的菜 ────────────────────────────────


def _card(dish_id, name, labels=(), minutes=None, ingredients=()):
    return RecipeCard(
        dish_id=dish_id,
        name=name,
        raw_label=list(labels),
        duration_min=minutes,
        ingredients=[Ingredient(name=raw, normalized=norm) for raw, norm in ingredients],
    )


CARDS = {
    c.dish_id: c
    for c in [
        _card("r1", "清蒸鲈鱼", ["清淡"], 20, [("鲈鱼", "鱼")]),
        _card("r2", "水煮肉片", ["麻辣"], 25, [("猪里脊", "猪肉")]),
        _card("r3", "番茄蛋汤", ["家常"], 15, [("鸡蛋", "鸡蛋")]),
        _card("r4", "蒜蓉西兰花", ["家常"], 10),
        _card("r5", "麻婆豆腐", ["麻辣"], 15, [("豆腐", "豆制品")]),
        _card("r6", "清炒时蔬", ["清淡"], 12),
        _card("r7", "辣子鸡", ["香辣"], 30),
        _card("r8", "香煎鸡翅", ["家常"], 18, [("鸡翅", "鸡翅")]),
        _card("r9", "冬瓜虾仁汤", ["减脂"], 15, [("虾仁", "虾")]),
        _card("r10", "红枣乌鸡汤", ["补气血"], 40),
        _card("r11", "番茄鸡蛋面", ["家常"], 15, [("面条", "面条"), ("鸡蛋", "鸡蛋")]),
        _card("r12", "葱油饼", ["家常"], 20, [("面粉", "面粉")]),
    ]
}
BY_ROLE = {
    "热菜": ["r1", "r2", "r6", "r5", "r7", "r8", "r4"],
    "汤羹": ["r3", "r9", "r10"],
    "主食": ["r12", "r11"],
}


def _violates(card, stack):
    hard = stack.hard
    if "spicy" in hard.forbidden_tags and any("辣" in label for label in card.raw_label):
        return True
    names = {i.normalized for i in card.ingredients}
    return bool(names & {*hard.allergens, *hard.forbidden_ingredients})


def _candidates(slot, stack):
    return [
        ScoredRecipe(recipe=CARDS[i], score=1.0)
        for i in BY_ROLE.get(slot.role, [])
        if not _violates(CARDS[i], stack)
    ]


SOURCES = patch.Sources(
    candidates=_candidates,
    slot_check=lambda slot, stack: not _violates(CARDS[slot.recipe_id], stack),
    recipes=CARDS.get,
)


def _with_plan(stack, slots):
    """模拟第 1 轮 solver/compose 出的方案。"""
    people = stack.structure.people
    plan = [
        PlanSlot(
            slot_id=f"slot-{i}",
            role=role,
            dish_name=CARDS[rid].name,
            recipe_id=rid,
            source="library",
            content_hash=rid,
            servings=people,
        )
        for i, (role, rid) in enumerate(slots, start=1)
    ]
    return stack.model_copy(update={"plan_versions": [PlanVersion(version=1, turn=1, slots=plan)]})


def _converse(case_id, first_plan, profile_id=None):
    """第 1 轮出方案，之后每轮 constraint.update → patch.reflow，返回每轮的 PatchResult。"""
    messages = CASES[case_id]
    stack = _with_plan(
        constraint.update(_start(profile_id), messages[0], turn=1, now=NOW), first_plan
    )
    results = []
    for turn, message in enumerate(messages[1:], start=2):
        after = constraint.update(stack, message, turn=turn, now=NOW)
        snapshot = (stack.model_dump(), after.model_dump())
        result = patch.reflow(stack, after, SOURCES)
        assert (stack.model_dump(), after.model_dump()) == snapshot  # 两边都是纯函数
        results.append(result)
        stack = result.stack
    return results


def _names(result):
    return [s.dish_name for s in result.plan.slots]


def test_reflow_case15_replaces_only_spicy_dish():
    (second,) = _converse(15, [("热菜", "r1"), ("热菜", "r2"), ("汤羹", "r3")])
    assert _names(second) == ["清蒸鲈鱼", "清炒时蔬", "番茄蛋汤"]
    assert second.changed_slots == ("slot-2",)
    assert second.notes == ()
    # 新方案的栈仍带着本轮合并后的约束。
    assert second.stack.hard.forbidden_tags == ["spicy"]


def test_reflow_case16_rescales_and_swaps_one_dish_for_fat_loss():
    (second,) = _converse(16, [("热菜", "r1"), ("热菜", "r4"), ("汤羹", "r3")])
    assert _names(second) == ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜虾仁汤"]
    assert second.changed_slots == ("slot-3",)
    assert [s.servings for s in second.plan.slots] == [2, 2, 2]


def test_reflow_case18_more_guests_rescales_and_asks_for_more_dishes():
    """「几个人」先按 4 人，改成 6 人后默认菜数跟着变：原菜不动，补槽位（这里候选池没有可补的菜）。"""
    (second,) = _converse(18, [("热菜", "r1"), ("热菜", "r4"), ("汤羹", "r3")])
    assert second.changed_slots == ()
    assert [s.servings for s in second.plan.slots] == [6, 6, 6]
    assert [s.content_hash for s in second.plan.slots] == ["r1", "r4", "r3"]
    assert second.notes == ("菜数增加了，但暂时没找到合适的菜补上，先按现有菜品安排。",)


def test_reflow_case19_adds_efficacy_then_homestyle_changes_nothing():
    second, third = _converse(19, [("热菜", "r1"), ("热菜", "r4"), ("汤羹", "r3")])
    assert _names(second) == ["清蒸鲈鱼", "蒜蓉西兰花", "红枣乌鸡汤"]
    assert second.changed_slots == ("slot-3",)
    assert third.changed_slots == ()
    assert third.plan == second.plan


def test_reflow_noodle_wish_swaps_one_dish():
    """id8「想吃面」：桌上没有面条时只换最不贴合的一道。"""
    stack = _with_plan(_start(), [("热菜", "r1"), ("热菜", "r4"), ("主食", "r3")])
    after = constraint.update(stack, CASES[8][0], turn=2, now=NOW)
    result = patch.reflow(stack, after, SOURCES)
    assert _names(result) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄鸡蛋面"]
    assert result.changed_slots == ("slot-3",)


def test_reflow_case20_four_turns():
    second, third, fourth = _converse(20, [("热菜", "r1"), ("热菜", "r5"), ("汤羹", "r3")])

    # 第 2 轮：不吃辣 → 只换麻婆豆腐。
    assert _names(second) == ["清蒸鲈鱼", "清炒时蔬", "番茄蛋汤"]
    assert second.changed_slots == ("slot-2",)
    # 第 3 轮：主菜考虑鱼或鸡翅，桌上已有鲈鱼，不动。
    assert third.changed_slots == ()
    # 第 4 轮：20+12+15=47 超过 45 分钟，只换最耗时的鲈鱼，换成剩余 18 分钟内的鸡翅。
    assert _names(fourth) == ["香煎鸡翅", "清炒时蔬", "番茄蛋汤"]
    assert fourth.changed_slots == ("slot-1",)
    assert fourth.notes == ()
    assert [v.version for v in fourth.stack.plan_versions] == [1, 2, 3]
    assert fourth.stack.conflicts[0].kind == "hard_soft"


# ── 忌口/素食/菜数 三处修补（2026-11-23）────────────────────────────────
#
# 线上实测：「不吃蒜」仍出蚝油生菜（配料蒜蓉）、「不要葱蒜」完全不过滤、
# 「我吃素」出荤菜、「把第二道菜换成…」把菜数改成 2 并出现「未满足：2道菜」。


def test_conjoined_forbidden_items_are_split():
    """「不要葱蒜」是两样东西，不是一种叫「葱蒜」的食材。"""
    found = constraint.extract("两个人的晚饭，三菜一汤，不要葱蒜").found
    values = {f.value for f in found if f.path == "hard.forbidden_ingredients"}
    assert {"葱", "蒜"} <= values


@pytest.mark.parametrize("message", ["不要葱姜蒜", "不吃葱蒜"])
def test_three_item_compounds_are_split(message):
    found = constraint.extract(message).found
    values = {f.value for f in found if f.path == "hard.forbidden_ingredients"}
    assert {"葱", "蒜"} <= values


@pytest.mark.parametrize(
    "message",
    ["把第二道菜换成清淡一点的", "把第2道菜换掉，其他不变", "第二道菜我不喜欢，换一个"],
)
def test_ordinal_dish_reference_is_not_a_dish_count(message):
    """「第二道菜」是指代，不是「一共 2 道菜」。"""
    found = constraint.extract(message).found
    assert all(f.path != "structure.dish_count" for f in found)


def test_plain_dish_count_still_works():
    found = constraint.extract("两个人晚饭，四道菜").found
    assert any(getattr(f, "path", None) == "structure.role_plan" or f.path == "structure.dish_count" for f in found)


def test_eat_su_maps_to_vegetarian_not_vegan():
    """「吃素」通常是蛋奶素，不能直接并入纯素。"""
    found = constraint.extract("我吃素，两个人晚饭三菜一汤").found
    tags = {f.value for f in found if f.path == "hard.forbidden_tags"}
    assert tags == {"vegetarian"}


def test_chunsu_still_maps_to_vegan():
    found = constraint.extract("纯素，两个人晚饭三菜一汤").found
    tags = {f.value for f in found if f.path == "hard.forbidden_tags"}
    assert tags == {"vegan"}


def test_meat_part_words_are_in_dictionary():
    """牛筋/牛蹄筋 这类部位词要进词典：规则和模型兜底都只认词典里有的食材。"""
    found = constraint.extract("我不吃牛筋").found
    assert any(f.path == "hard.forbidden_ingredients" and f.value == "牛筋" for f in found)
