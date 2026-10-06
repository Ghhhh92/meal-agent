"""dialog/patch.py 单测。候选与硬约束判断都用假数据注入，不依赖 retrieval / verify。"""

import pytest

from dialog import patch
from dialog.router import Intent, Route, route
from solver.schema import (
    ConstraintStack,
    Exclusion,
    GlobalMetrics,
    Ingredient,
    PlanSlot,
    PlanVersion,
    RecipeCard,
    ScoredRecipe,
    SessionMeta,
)

NOW = "2026-10-01T12:00:00+08:00"


def _slot(slot_id, role, name, recipe_id):
    return PlanSlot(
        slot_id=slot_id,
        role=role,
        dish_name=name,
        recipe_id=recipe_id,
        source="library",
        content_hash=recipe_id,
        servings=2,
        reason_codes=["测试"],
    )


V1_SLOTS = [
    _slot("slot-1", "热菜", "清蒸鲈鱼", "r1"),
    _slot("slot-2", "热菜", "蒜蓉西兰花", "r2"),
    _slot("slot-3", "汤羹", "番茄蛋汤", "r3"),
]


def _stack(turn=2, slots=V1_SLOTS):
    return ConstraintStack(
        meta=SessionMeta(
            session_id="s-patch",
            turn=turn,
            trace_id="t-patch",
            source_mode="explicit",
            created_at=NOW,
            updated_at=NOW,
        ),
        structure={"people": 2},
        plan_versions=[
            PlanVersion(
                version=1,
                turn=1,
                slots=list(slots),
                global_metrics=GlobalMetrics(meat_veg="1:2", cold_hot="0:3"),
            )
        ],
    )


def _card(recipe_id, name, role="其他", labels=(), minutes=None):
    return RecipeCard(
        dish_id=recipe_id, name=name, role=role, raw_label=list(labels), duration_min=minutes
    )


def _scored(recipe_id, name, role="其他", labels=(), minutes=None):
    return ScoredRecipe(recipe=_card(recipe_id, name, role, labels, minutes), score=1.0)


def _sources(pool=None, check=None, cards=()):
    by_id = {c.dish_id: c for c in cards}
    for items in (pool or {}).values():
        for c in items:
            by_id.setdefault(c.recipe.dish_id, c.recipe)
    return patch.Sources(
        candidates=Pool(pool or {}),
        slot_check=check or (lambda slot, stack: True),
        recipes=by_id.get,
    )


class Pool:
    """按槽位 role 返回候选，并记下被问过哪些槽位。"""

    def __init__(self, by_role):
        self.by_role = by_role
        self.asked = []

    def __call__(self, slot, stack):
        self.asked.append(slot.slot_id)
        return self.by_role.get(slot.role, [])


POOL = {
    "热菜": [_scored("r1", "清蒸鲈鱼"), _scored("r4", "白灼虾"), _scored("r5", "清炒菜心")],
    "汤羹": [_scored("r3", "番茄蛋汤"), _scored("r6", "冬瓜排骨汤", role="汤羹")],
}


def _all_ok(slot, stack):
    return True


def _names(plan):
    return [s.dish_name for s in plan.slots]


# ── 局部替换 ─────────────────────────────────────────────────────────────


def test_replace_only_touches_target_slot():
    stack = _stack()
    before = stack.model_dump()
    pool = Pool(POOL)

    result = patch.replace_slot(stack, "清蒸鲈鱼", "把清蒸鲈鱼换掉，太腥了", pool)

    assert stack.model_dump() == before  # 纯函数：入参不变
    assert pool.asked == ["slot-1"]  # 只重算被换的槽位
    assert result.changed_slots == ("slot-1",)
    assert result.plan is result.stack.plan_versions[-1]
    assert result.plan.version == 2 and result.plan.turn == 2
    assert result.stack.plan_versions[0].superseded_by == 2
    # 原槽位的菜和 slot_id 都还在，没被改到的槽位逐字不变。
    new_slot, *rest = result.plan.slots
    assert (new_slot.slot_id, new_slot.role, new_slot.dish_name) == ("slot-1", "热菜", "白灼虾")
    assert new_slot.servings == 2
    assert rest == V1_SLOTS[1:]
    assert result.notes == ()


def test_replace_records_exclusion():
    result = patch.replace_slot(_stack(turn=3), "清蒸鲈鱼", "清蒸鲈鱼太腻了不要", Pool(POOL))

    (ex,) = result.stack.exclusions
    assert ex.model_dump() == {
        "target": "清蒸鲈鱼",
        "target_type": "dish_name",
        "scope": "dish",
        "slot_id": "slot-1",
        "reason_raw": "清蒸鲈鱼太腻了不要",
        "reason_code": "too_heavy",
        "turn": 3,
        "expires_at_turn": None,
    }


@pytest.mark.parametrize(
    ("target", "slot_id"),
    [
        ("那个汤", "slot-3"),
        ("汤", "slot-3"),
        ("这碗汤", "slot-3"),
        ("西兰花", "slot-2"),
        ("那道鱼", "slot-1"),
    ],
)
def test_replace_locates_by_kind_or_partial_name(target, slot_id):
    result = patch.replace_slot(_stack(), target, "换掉", Pool(POOL))
    assert result.changed_slots == (slot_id,)


def test_replace_locates_soup_by_name_when_role_is_missing():
    slots = [*V1_SLOTS[:2], _slot("slot-3", "其他", "番茄蛋汤", "r3")]
    pool = Pool({"其他": [_scored("r6", "冬瓜排骨汤")]})
    result = patch.replace_slot(_stack(slots=slots), "那个汤", "换个汤", pool)
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜排骨汤"]


@pytest.mark.parametrize("target", ["菜", "这道", None, "宫保鸡丁"])
def test_replace_does_not_guess_when_target_is_ambiguous(target):
    stack = _stack()
    result = patch.replace_slot(stack, target, "换一个", Pool(POOL))

    assert result.stack == stack and result.stack is not stack
    assert result.changed_slots == ()
    assert result.plan.version == 1
    assert len(result.notes) == 1


def test_generic_target_works_when_plan_has_one_dish():
    stack = _stack(slots=[V1_SLOTS[0]])
    result = patch.replace_slot(stack, "这道", "这道不要", Pool(POOL))
    assert _names(result.plan) == ["白灼虾"]


def test_any_one_replaces_last_dish_and_says_which():
    """「换一道」没说哪道：换最后一道，并告诉用户换的是哪道。"""
    result = patch.replace_slot(_stack(), "一道", "换一道", Pool(POOL))

    assert result.changed_slots == ("slot-3",)
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜排骨汤"]
    assert result.notes == ("换掉的是「番茄蛋汤」；想换别的，说一下菜名就行。",)


@pytest.mark.parametrize(("target", "utterance"), [("这道", "不要这道"), ("一道", "再换一道")])
def test_pointer_refers_to_dish_just_swapped_in(target, utterance):
    """刚换上一道菜，接着说「不要这道」「再换一道」，指的就是刚换上的那道。"""
    first = patch.replace_slot(_stack(), "清蒸鲈鱼", "换掉清蒸鲈鱼", Pool(POOL))
    second_turn = first.stack.model_copy(deep=True)
    second_turn.meta.turn = 3

    result = patch.replace_slot(second_turn, target, utterance, Pool(POOL))

    assert result.changed_slots == ("slot-1",)
    assert _names(result.plan) == ["清炒菜心", "蒜蓉西兰花", "番茄蛋汤"]
    assert result.notes == ()
    assert [e.target for e in result.stack.exclusions] == ["清蒸鲈鱼", "白灼虾"]


def test_replace_skips_excluded_and_dishes_already_on_table():
    pool = Pool(
        {
            "热菜": [
                _scored("r1", "清蒸鲈鱼"),
                _scored("r2", "蒜蓉西兰花"),
                _scored("r9", "白灼虾"),
                _scored("r5", "清炒菜心"),
            ]
        }
    )
    first = patch.replace_slot(_stack(), "清蒸鲈鱼", "换掉", pool)
    assert _names(first.plan)[0] == "白灼虾"

    # 第 3 轮又不要白灼虾：清蒸鲈鱼在黑名单、西兰花已在桌上，只能选清炒菜心。
    second_stack = first.stack.model_copy(deep=True)
    second_stack.meta.turn = 3
    second = patch.replace_slot(second_stack, "白灼虾", "换掉", pool)
    assert _names(second.plan) == ["清炒菜心", "蒜蓉西兰花", "番茄蛋汤"]
    assert [e.target for e in second.stack.exclusions] == ["清蒸鲈鱼", "白灼虾"]


def test_replace_without_candidates_keeps_original_and_explains():
    pool = Pool({"汤羹": [_scored("r3", "番茄蛋汤")]})  # 只剩被换掉的那道
    result = patch.replace_slot(_stack(), "那个汤", "汤换掉", pool)

    assert result.changed_slots == ()
    assert result.plan.version == 1
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤"]
    assert result.notes == ("暂时没有合适的菜替换「番茄蛋汤」，先保留原菜。",)
    # 用户的否定仍然记下，下一次重算会避开。
    assert [e.target for e in result.stack.exclusions] == ["番茄蛋汤"]


# ── 整桌否定 ─────────────────────────────────────────────────────────────


def test_reject_replaces_every_slot_and_blacklists_whole_plan():
    pool = Pool(
        {
            "热菜": [_scored("r1", "清蒸鲈鱼"), _scored("r4", "白灼虾"), _scored("r5", "清炒菜心")],
            "汤羹": [_scored("r6", "冬瓜排骨汤")],
        }
    )
    result = patch.reject_plan(_stack(), "这桌不行", pool)

    assert [s.slot_id for s in result.plan.slots] == ["slot-1", "slot-2", "slot-3"]
    # 两个热菜槽位不会选到同一道菜。
    assert _names(result.plan) == ["白灼虾", "清炒菜心", "冬瓜排骨汤"]
    assert result.changed_slots == ("slot-1", "slot-2", "slot-3")
    assert {(e.target, e.scope, e.slot_id) for e in result.stack.exclusions} == {
        ("清蒸鲈鱼", "whole_plan", None),
        ("蒜蓉西兰花", "whole_plan", None),
        ("番茄蛋汤", "whole_plan", None),
    }


def test_reject_keeps_slots_that_cannot_be_replaced():
    pool = Pool({"热菜": [_scored("r4", "白灼虾")]})
    result = patch.reject_plan(_stack(), "全都不要", pool)

    assert _names(result.plan) == ["白灼虾", "蒜蓉西兰花", "番茄蛋汤"]
    assert result.changed_slots == ("slot-1",)
    assert len(result.notes) == 2


# ── 回溯 ─────────────────────────────────────────────────────────────────


def _after_replace():
    """第 1 轮出 v1，第 2 轮把鲈鱼换成白灼虾得到 v2；返回第 3 轮开始时的栈。"""
    replaced = patch.replace_slot(_stack(turn=2), "清蒸鲈鱼", "换掉", Pool(POOL)).stack
    stack = replaced.model_copy(deep=True)
    stack.meta.turn = 3
    return stack


def test_rollback_appends_copy_of_previous_version_and_undoes_exclusions():
    stack = _after_replace()
    assert len(stack.exclusions) == 1

    result = patch.rollback(stack, "还是之前那个吧", Pool(POOL), _all_ok)

    assert [v.version for v in result.stack.plan_versions] == [1, 2, 3]
    assert result.stack.plan_versions[1].superseded_by == 3
    assert result.plan.turn == 3
    assert result.plan.slots == V1_SLOTS
    assert result.plan.global_metrics == GlobalMetrics(meat_veg="1:2", cold_hot="0:3")
    assert result.changed_slots == ("slot-1",)
    assert result.stack.exclusions == []


def test_rollback_to_first_version():
    stack = _after_replace()
    second = patch.replace_slot(stack, "那个汤", "换个汤", Pool(POOL)).stack.model_copy(deep=True)
    second.meta.turn = 4

    previous = patch.rollback(second, "换回去", Pool(POOL), _all_ok)
    first = patch.rollback(second, "还是最开始那个好", Pool(POOL), _all_ok)

    assert _names(previous.plan) == ["白灼虾", "蒜蓉西兰花", "番茄蛋汤"]
    assert [e.target for e in previous.stack.exclusions] == ["清蒸鲈鱼"]
    assert _names(first.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤"]
    assert first.stack.exclusions == []


def test_rollback_does_not_restore_dishes_that_break_newer_hard_constraints():
    stack = _after_replace()
    stack.hard.allergens = ["鱼"]  # 第 2、3 轮之间新加的过敏原，不随回溯撤销

    def no_fish(slot, current):
        assert current.hard.allergens == ["鱼"]
        return "鱼" not in slot.dish_name

    result = patch.rollback(stack, "还是之前那个", Pool(POOL), no_fish)

    assert _names(result.plan) == ["白灼虾", "蒜蓉西兰花", "番茄蛋汤"]
    assert result.notes == ("「清蒸鲈鱼」不符合您后来补充的要求，已换成「白灼虾」。",)
    assert result.stack.hard.allergens == ["鱼"]


def test_rollback_drops_violating_dish_when_nothing_can_replace_it():
    stack = _after_replace()
    result = patch.rollback(
        stack, "还是之前那个", Pool({}), lambda slot, current: slot.slot_id != "slot-1"
    )

    assert _names(result.plan) == ["蒜蓉西兰花", "番茄蛋汤"]
    assert result.changed_slots == ("slot-1",)
    assert result.notes == ("「清蒸鲈鱼」不符合您后来补充的要求，暂时没有合适的替换，先去掉了。",)


def test_rollback_with_single_version_is_a_no_op():
    stack = _stack()
    result = patch.rollback(stack, "换回去", Pool(POOL), _all_ok)
    assert result.stack == stack and result.stack is not stack
    assert result.notes == ("目前只有这一版方案，先保持不变。",)


# ── 版本栈 ───────────────────────────────────────────────────────────────


def test_keeps_only_latest_versions():
    stack = _stack()
    for turn in range(2, 9):
        stack = stack.model_copy(deep=True)
        stack.meta.turn = turn
        stack = patch.reject_plan(stack, "这桌不行", Pool(POOL)).stack
        stack.exclusions = []  # 让候选能循环使用，只看版本数

    versions = [v.version for v in stack.plan_versions]
    assert len(versions) == patch.MAX_PLAN_VERSIONS
    assert versions == sorted(versions) and versions[-1] == max(versions)


# ── 分派与 router 联动 ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("把清蒸鲈鱼换掉", ["白灼虾", "蒜蓉西兰花", "番茄蛋汤"]),
        ("那个汤不要了", ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜排骨汤"]),
        ("这桌不行", ["白灼虾", "清炒菜心", "冬瓜排骨汤"]),
    ],
)
def test_apply_with_router_output(message, expected):
    stack = _stack()
    r = route(message, _names(stack.plan_versions[-1]))
    result = patch.apply(r, stack, stack, message, _sources(POOL))
    assert _names(result.plan) == expected


def test_apply_rejects_clarify():
    with pytest.raises(ValueError):
        patch.apply(Route(Intent.CLARIFY, "no_information"), _stack(), _stack(), "", _sources())


def test_requires_existing_plan():
    stack = _stack()
    stack.plan_versions = []
    with pytest.raises(ValueError):
        patch.replace_slot(stack, "汤", "换个汤", Pool(POOL))


@pytest.mark.parametrize(
    ("utterance", "code"),
    [
        ("天天吃这个，吃腻了", "repetitive"),
        ("太腻了", "too_heavy"),
        ("有点辣", "too_spicy"),
        ("做起来太麻烦", "too_complex"),
        ("不喜欢", "dislike"),
    ],
)
def test_reason_code(utterance, code):
    result = patch.replace_slot(_stack(), "清蒸鲈鱼", utterance, Pool(POOL))
    assert result.stack.exclusions[0].reason_code == code


# ── 局部替换：点名换成某道菜、黑名单过期、不共享对象 ─────────────────────


def test_replace_by_ordinal():
    """「第二道不想吃」按方案顺序定位，不当成随便换一道。"""
    result = patch.replace_slot(_stack(), "第二道", "第二道不想吃，换一个", Pool(POOL))
    assert result.changed_slots == ("slot-2",)
    assert _names(result.plan)[0] == "清蒸鲈鱼"


def test_ordinal_out_of_range_changes_nothing():
    result = patch.replace_slot(_stack(), "第五道", "第五道不要", Pool(POOL))
    assert result.changed_slots == ()


def test_pointing_after_a_swap_means_the_dish_just_swapped_in():
    """「那道菜也不要」：刚换上一道菜后，指的就是它。"""
    first = patch.replace_slot(_stack(), "清蒸鲈鱼", "把清蒸鲈鱼换掉", Pool(POOL))
    second = patch.replace_slot(
        _next(first.stack), route("那道菜也不要", ["白灼虾"]).target, "那道菜也不要", Pool(POOL)
    )
    assert second.changed_slots == ("slot-1",)


def test_replace_prefers_named_dish():
    pool = Pool({"汤羹": [_scored("r13", "紫菜蛋花汤"), _scored("r6", "冬瓜排骨汤")]})
    result = patch.replace_slot(_stack(), "汤", "把汤换成冬瓜排骨汤", pool, "冬瓜排骨汤")
    assert _names(result.plan)[2] == "冬瓜排骨汤"
    assert result.notes == ()


def test_replace_says_so_when_named_dish_is_missing():
    pool = Pool({"汤羹": [_scored("r13", "紫菜蛋花汤"), _scored("r6", "冬瓜排骨汤")]})
    result = patch.replace_slot(_stack(), "汤", "把汤换成冬瓜汤", pool, "冬瓜汤")
    assert _names(result.plan)[2] == "紫菜蛋花汤"
    assert result.notes == ("菜谱库里没找到「冬瓜汤」，先换成了「紫菜蛋花汤」。",)


def test_named_dish_beats_soft_preference():
    stack = _stack()
    stack.soft.taste = {"sweet": -1.0}
    pool = Pool({"汤羹": [_scored("r13", "紫菜蛋花汤"), _scored("r8", "红豆沙", labels=["甜"])]})
    result = patch.replace_slot(stack, "汤", "换成红豆沙", pool, "红豆沙")
    assert _names(result.plan)[2] == "红豆沙"


def test_replace_prefers_dishes_matching_current_preferences():
    stack = _stack()
    stack.soft.taste = {"sweet": -1.0}
    pool = Pool({"汤羹": [_scored("r8", "红豆沙", labels=["甜"]), _scored("r13", "紫菜蛋花汤")]})
    result = patch.replace_slot(stack, "汤", "换个汤", pool)
    assert _names(result.plan)[2] == "紫菜蛋花汤"


def test_result_shares_no_objects_with_input_or_history():
    stack = _stack()
    result = patch.replace_slot(stack, "清蒸鲈鱼", "换掉", Pool(POOL))

    result.plan.slots[1].dish_name = "改过的名字"
    result.plan.slots[1].reason_codes.append("改过")

    assert stack.plan_versions[0].slots[1] == V1_SLOTS[1]
    assert result.stack.plan_versions[0].slots[1] == V1_SLOTS[1]


@pytest.mark.parametrize(
    ("expires", "expected"), [(2, "白灼虾"), (3, "清炒菜心"), (None, "清炒菜心")]
)
def test_expired_exclusions_no_longer_block(expires, expected):
    stack = _stack(turn=2)
    stack.exclusions = [
        Exclusion(
            target="白灼虾",
            target_type="dish_name",
            scope="dish",
            reason_raw="不要",
            reason_code="dislike",
            turn=1,
            expires_at_turn=expires,
        )
    ]
    result = patch.replace_slot(stack, "清蒸鲈鱼", "换掉", Pool(POOL))
    assert _names(result.plan)[0] == expected


# ── 约束追加：只换受影响的菜 ─────────────────────────────────────────────

# 第 1 轮方案三道菜的卡片：鲈鱼清淡 20 分钟，西兰花偏咸 10 分钟，番茄蛋汤偏甜 15 分钟。
V1_CARDS = [
    _card("r1", "清蒸鲈鱼", labels=["清淡"], minutes=20),
    _card("r2", "蒜蓉西兰花", labels=["咸"], minutes=10),
    _card("r3", "番茄蛋汤", labels=["甜"], minutes=15),
]


def _next(stack):
    """模拟 dialog/constraint 合并之后的栈：深拷贝 + 轮次加一，再由测试改约束。"""
    after = stack.model_copy(deep=True)
    after.meta.turn += 1
    return after


def _reflow(after, pool=None, check=None, cards=V1_CARDS, before=None):
    before = before or _stack()
    return patch.reflow(before, after, _sources(pool, check, cards))


def test_new_hard_constraint_replaces_only_violating_dish():
    """对应官方 id15 第 2 轮「别做辣的，口味清淡一点」。"""
    slots = [V1_SLOTS[0], _slot("slot-2", "热菜", "水煮肉片", "r2"), V1_SLOTS[2]]
    before = _stack(slots=slots)
    after = _next(before)
    after.hard.forbidden_tags = ["spicy"]
    after.soft.taste = {"spicy": -1.0, "light": 0.8}
    cards = [V1_CARDS[0], _card("r2", "水煮肉片", labels=["麻辣"], minutes=25), V1_CARDS[2]]
    pool = {
        "热菜": [_scored("r7", "辣子鸡", labels=["辣"]), _scored("r4", "白灼虾", labels=["清淡"])]
    }

    def no_spicy(slot, stack):
        return not ("spicy" in stack.hard.forbidden_tags and slot.recipe_id == "r2")

    result = _reflow(after, pool, no_spicy, cards, before)

    assert _names(result.plan) == ["清蒸鲈鱼", "白灼虾", "番茄蛋汤"]
    assert result.changed_slots == ("slot-2",)
    assert result.plan.slots[0] == slots[0] and result.plan.slots[2] == slots[2]
    assert result.plan.version == 2 and result.plan.turn == 3
    assert result.notes == ()


def test_stronger_soft_preference_replaces_only_clashing_dish():
    """对应官方 id17 第 2 轮「别太甜」：只换带甜味标签的汤，偏咸的西兰花不动。"""
    after = _next(_stack())
    after.soft.taste = {"sweet": -0.8}
    pool = {"汤羹": [_scored("r8", "红豆沙", labels=["甜"]), _scored("r6", "冬瓜排骨汤")]}

    result = _reflow(after, pool)

    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜排骨汤"]
    assert result.changed_slots == ("slot-3",)
    assert result.plan.global_metrics == GlobalMetrics()


def test_sweet_tendency_counts_as_clash():
    after = _next(_stack())
    after.soft.taste = {"sweet": -0.8}
    cards = [*V1_CARDS[:2], RecipeCard(dish_id="r3", name="番茄蛋汤", nutrition_tendency={"糖": 2})]
    result = _reflow(after, {"汤羹": [_scored("r6", "冬瓜排骨汤")]}, cards=cards)
    assert result.changed_slots == ("slot-3",)


def test_weak_preference_changes_nothing():
    after = _next(_stack())
    after.soft.taste = {"sweet": -0.3}  # 「稍微少点甜」不到明确不要的强度
    result = _reflow(after, {"汤羹": [_scored("r6", "冬瓜排骨汤")]})
    assert result.changed_slots == ()
    assert result.plan.version == 1


def test_only_dimensions_changed_this_turn_are_checked():
    before = _stack()
    before.soft.taste = {"sweet": -1.0}  # 上一轮就说过，这一轮没变
    after = _next(before)
    after.soft.taste["sodium"] = -0.2
    result = _reflow(after, {"汤羹": [_scored("r6", "冬瓜排骨汤")]}, before=before)
    assert result.changed_slots == ()


def test_clashing_dish_without_alternative_is_kept_and_explained():
    after = _next(_stack())
    after.soft.taste = {"sweet": -1.0}
    result = _reflow(after, {"汤羹": [_scored("r8", "红豆沙", labels=["甜"])]})

    assert result.plan.version == 1
    assert result.notes == ("暂时没有更合适的菜替换「番茄蛋汤」，先保留原菜。",)


def test_per_dish_time_limit():
    after = _next(_stack())
    after.time_budget.per_dish_max_minutes = 10
    pool = {
        "热菜": [_scored("r9", "红烧肉", minutes=60), _scored("r10", "清炒菜心", minutes=8)],
        "汤羹": [_scored("r11", "紫菜蛋花汤"), _scored("r12", "丝瓜汤", minutes=5)],
    }
    result = _reflow(after, pool)

    # 时长未知的紫菜蛋花汤不算满足时间要求。
    assert _names(result.plan) == ["清炒菜心", "蒜蓉西兰花", "丝瓜汤"]
    assert result.changed_slots == ("slot-1", "slot-3")


def test_total_time_replaces_longest_dish_within_remaining_budget():
    """对应官方 id20 第 4 轮「整体别超过45分钟」的处理方式：20+10+15=45 超过 30。"""
    after = _next(_stack())
    after.time_budget.max_minutes = 30
    pool = {"热菜": [_scored("r4", "白灼虾", minutes=8), _scored("r10", "清炒菜心", minutes=5)]}

    result = _reflow(after, pool)

    # 去掉最耗时的鲈鱼后只剩 30-10-15=5 分钟。
    assert _names(result.plan) == ["清炒菜心", "蒜蓉西兰花", "番茄蛋汤"]
    assert result.notes == ()


def test_total_time_still_over_is_explained():
    after = _next(_stack())
    after.time_budget.max_minutes = 30
    result = _reflow(after, {"热菜": [_scored("r4", "白灼虾", minutes=8)]})
    # 缺的是一组更快的搭配，只说总时长，不逐道说「没得换」。
    assert result.notes == (
        "按现有菜谱，总时长约 45 分钟，可能超过 30 分钟，暂时凑不出更快的搭配。",
    )


def test_new_efficacy_replaces_one_least_fitting_dish():
    """对应官方 id16「最近在减脂」：桌上没有一道减脂菜时只换一道。"""
    after = _next(_stack())
    after.soft.efficacy = ["减脂"]
    pool = {
        "热菜": [_scored("r4", "白灼虾", labels=["减脂"])],
        "汤羹": [_scored("r6", "冬瓜排骨汤"), _scored("r13", "冬瓜虾仁汤", labels=["减脂"])],
    }
    result = _reflow(after, pool)

    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜虾仁汤"]
    assert result.changed_slots == ("slot-3",)


def test_efficacy_already_on_table_changes_nothing():
    after = _next(_stack())
    after.soft.efficacy = ["减脂餐"]
    cards = [V1_CARDS[0], _card("r2", "蒜蓉西兰花", labels=["减脂"]), V1_CARDS[2]]
    result = _reflow(after, {"汤羹": [_scored("r6", "冬瓜排骨汤")]}, cards=cards)
    assert result.changed_slots == ()


def test_unsatisfiable_efficacy_is_explained_without_changes():
    """对应官方 id19「补气血」：库里找不到时方案不动，说明一句。"""
    after = _next(_stack())
    after.soft.efficacy = ["补气血"]
    result = _reflow(after, POOL)
    assert result.changed_slots == ()
    assert result.notes == ("菜谱库里暂时没找到符合「补气血」的菜，先按现有方案安排。",)


def test_main_protein_hint_already_satisfied():
    """对应官方 id20 第 3 轮「主菜可以考虑鱼或者鸡翅」：桌上已有鲈鱼就不动。"""
    after = _next(_stack())
    after.shared.main_protein_hint = ["鱼", "鸡翅"]
    result = _reflow(after, POOL)
    assert result.changed_slots == ()
    assert result.notes == ()


def test_more_people_with_explicit_dish_count_only_rescales_servings():
    """用户说过几道菜：人数再变也只改份量，菜不换、不补。"""
    before = _stack()
    before.structure.dish_count = 3
    after = _next(before)
    after.structure.people = 6
    result = _reflow(after, POOL, before=before)

    assert result.changed_slots == ()
    assert result.plan.version == 2
    assert [s.servings for s in result.plan.slots] == [6, 6, 6]
    assert [s.content_hash for s in result.plan.slots] == ["r1", "r2", "r3"]
    assert result.plan.global_metrics == GlobalMetrics(meat_veg="1:2", cold_hot="0:3")


def test_more_people_without_dish_count_adds_default_dishes():
    """对应官方 id18「大概六个人」：没说过菜数时按默认值补菜，和第 1 轮就说 6 人的结果一致。"""
    after = _next(_stack())
    after.structure.people = 6
    pool = {
        "其他": [_scored("r14", "凉拌木耳"), _scored("r15", "清炒时蔬"), _scored("r16", "白灼虾")]
    }
    result = _reflow(after, pool)

    assert _names(result.plan) == [
        "清蒸鲈鱼",
        "蒜蓉西兰花",
        "番茄蛋汤",
        "凉拌木耳",
        "清炒时蔬",
        "白灼虾",
    ]
    assert [s.servings for s in result.plan.slots] == [6] * 6
    assert result.changed_slots == ("slot-4", "slot-5", "slot-6")


def test_fewer_people_drops_default_dishes_and_says_so():
    before = _stack(slots=[*V1_SLOTS, _slot("slot-4", "热菜", "清炒菜心", "r5")])
    before.structure.people = 4
    after = _next(before)
    after.structure.people = 2
    result = _reflow(after, POOL, before=before)
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤"]
    assert result.notes == ("按3道菜调整，去掉了「清炒菜心」。",)


def test_more_dishes_adds_slots_and_keeps_existing():
    after = _next(_stack())
    after.structure.dish_count = 5
    pool = {"其他": [_scored("r14", "凉拌木耳"), _scored("r15", "清炒时蔬")]}
    result = _reflow(after, pool)

    assert [s.slot_id for s in result.plan.slots] == [f"slot-{i}" for i in range(1, 6)]
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤", "凉拌木耳", "清炒时蔬"]
    assert result.changed_slots == ("slot-4", "slot-5")


def test_added_slots_follow_role_plan():
    after = _next(_stack())
    after.structure.role_plan = {"凉菜": 1, "热菜": 2, "汤羹": 1}
    pool = {"凉菜": [_scored("r14", "凉拌木耳")]}
    result = _reflow(after, pool)
    assert result.plan.slots[-1].model_dump(include={"slot_id", "role", "dish_name"}) == {
        "slot_id": "slot-4",
        "role": "凉菜",
        "dish_name": "凉拌木耳",
    }


def test_more_dishes_without_candidates_is_explained():
    after = _next(_stack())
    after.structure.dish_count = 4
    result = _reflow(after, {})
    assert result.plan.version == 1
    assert result.notes == ("菜数增加了，但暂时没找到合适的菜补上，先按现有菜品安排。",)


def test_several_unfilled_slots_explained_once():
    after = _next(_stack())
    after.structure.dish_count = 6
    result = _reflow(after, {})
    assert result.notes == ("菜数增加了，但暂时没找到合适的菜补上，先按现有菜品安排。",)


def test_efficacy_matches_label_synonym():
    """「暖胃」在菜谱标签里写作「养胃」：对照表里的说法命中也算满足。"""
    after = _next(_stack())
    after.soft.efficacy = ["暖胃"]
    pool = {
        "汤羹": [
            _scored("r6", "冬瓜排骨汤", role="汤羹"),
            _scored("r13", "山药排骨汤", role="汤羹", labels=["养胃"]),
        ]
    }
    result = _reflow(after, pool)
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "山药排骨汤"]
    assert result.notes == ()


def test_seasoning_does_not_count_as_main_protein():
    """蒸鱼豉油、鱼香不算鱼：桌上没有真的鱼时要换上一道。"""
    slots = [
        _slot("slot-1", "热菜", "清蒸生蚝", "r21"),
        _slot("slot-2", "热菜", "鱼香茄子", "r22"),
        _slot("slot-3", "汤羹", "番茄蛋汤", "r3"),
    ]
    cards = [
        RecipeCard(
            dish_id="r21",
            name="清蒸生蚝",
            ingredients=[Ingredient(name="蒸鱼豉油", normalized="蒸鱼豉油")],
        ),
        _card("r22", "鱼香茄子"),
        V1_CARDS[2],
    ]
    before = _stack(slots=slots)
    after = _next(before)
    after.shared.main_protein_hint = ["鱼"]
    fish = _scored("r1", "清蒸鲈鱼", role="热菜")
    pool = {"热菜": [fish], "其他": [fish]}
    result = _reflow(after, pool, cards=cards, before=before)
    assert "清蒸鲈鱼" in _names(result.plan)
    assert len(result.changed_slots) == 1


def test_other_food_containing_the_word_is_not_a_match():
    """鲍鱼、鱿鱼含「鱼」字但不是鱼。"""
    assert not patch._satisfies(_card("r40", "葱油鲍鱼"), ("鱼",))
    assert not patch._satisfies(_card("r41", "铁板鱿鱼"), ("鱼",))
    assert patch._satisfies(_card("r42", "鲍鱼炖鲫鱼"), ("鱼",))


def test_whole_table_efficacy_is_not_checked_per_dish():
    """「均衡营养」说的是整桌搭配，不能说成「没找到符合均衡营养的菜」。"""
    after = _next(_stack())
    after.soft.efficacy = ["均衡营养"]
    result = _reflow(after, POOL)
    assert result.changed_slots == ()
    assert result.notes == ()


def test_want_prefers_same_role_then_any_role():
    """想吃面：同角色有面就换同角色的；没有时才不限角色，换上一道主食。"""
    after = _next(_stack())
    after.inventory.must_use = ["面条"]
    noodle = _scored("r30", "葱油拌面", role="主食", labels=[])
    noodle.recipe.ingredients = [Ingredient(name="面条", normalized="面条")]
    pool = {"其他": [noodle]}
    result = _reflow(after, pool)
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "葱油拌面"]
    assert result.plan.slots[-1].role == "主食"


def test_want_stays_in_role_when_role_plan_given():
    """用户定过 role_plan（四菜一汤）时，为满足诉求也不跨角色，免得汤被换成主食。"""
    before = _stack()
    before.structure.role_plan = {"热菜": 2, "汤羹": 1}
    after = _next(before)
    after.inventory.must_use = ["面条"]
    noodle = _scored("r30", "葱油拌面", role="主食")
    noodle.recipe.ingredients = [Ingredient(name="面条", normalized="面条")]
    result = _reflow(after, {"其他": [noodle]}, before=before)
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤"]
    assert result.notes == ("菜谱库里暂时没找到符合「面条」的菜，先按现有方案安排。",)


@pytest.mark.parametrize(
    ("structure", "expected"),
    [
        ({"dish_count": 2}, ["清蒸鲈鱼", "蒜蓉西兰花"]),
        ({"role_plan": {"热菜": 1, "汤羹": 1}}, ["清蒸鲈鱼", "番茄蛋汤"]),
    ],
)
def test_fewer_dishes_drops_extra_slots(structure, expected):
    after = _next(_stack())
    for key, value in structure.items():
        setattr(after.structure, key, value)
    result = _reflow(after, POOL)
    assert _names(result.plan) == expected


def test_violating_dish_without_alternative_is_dropped():
    after = _next(_stack())
    after.hard.allergens = ["鱼"]
    result = _reflow(after, {}, lambda slot, stack: "鱼" not in slot.dish_name)

    assert _names(result.plan) == ["蒜蓉西兰花", "番茄蛋汤"]
    assert result.notes == ("「清蒸鲈鱼」不符合您新补充的要求，暂时没有合适的替换，先去掉了。",)


def test_reflow_does_not_touch_inputs():
    before = _stack()
    after = _next(before)
    after.soft.taste = {"sweet": -1.0}
    snapshot = (before.model_dump(), after.model_dump())

    _reflow(after, {"汤羹": [_scored("r6", "冬瓜排骨汤")]}, before=before)

    assert (before.model_dump(), after.model_dump()) == snapshot


@pytest.mark.parametrize("intent", [Intent.CONSTRAINT_APPEND, Intent.CONFLICT_RESOLVE])
def test_apply_routes_constraint_changes_to_reflow(intent):
    before = _stack()
    after = _next(before)
    after.soft.taste = {"sweet": -1.0}
    sources = _sources({"汤羹": [_scored("r6", "冬瓜排骨汤")]}, cards=V1_CARDS)
    result = patch.apply(Route(intent, "default"), before, after, "别太甜", sources)
    assert _names(result.plan) == ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜排骨汤"]
