"""dialog/turn.py 单测。候选池和硬约束校验用假后端注入，不依赖 retrieval / verify。"""

from dialog import turn
from dialog.router import Intent
from solver.schema import Ingredient, RecipeCard

NOW = "2026-10-02T12:00:00+08:00"

CARDS = [
    RecipeCard(dish_id="r1", name="清蒸鲈鱼", allergens=["鱼"]),
    RecipeCard(dish_id="r2", name="蒜蓉西兰花"),
    RecipeCard(dish_id="r3", name="番茄蛋汤", role="汤羹", allergens=["蛋"]),
    RecipeCard(dish_id="r4", name="冬瓜排骨汤", role="汤羹"),
    RecipeCard(dish_id="r5", name="紫菜豆腐汤", role="汤羹", allergens=["大豆"]),
    RecipeCard(dish_id="r6", name="清炒菜心"),
    RecipeCard(dish_id="r7", name="花生炖猪蹄", allergens=["花生"]),
]
BY_ID = {c.dish_id: c for c in CARDS}


def _safe(card, stack):
    return not set(card.allergens) & set(stack.hard.allergens)


class FakeBackend:
    """假的检索 + 硬约束过滤：只按过敏原剔除，顺序固定。真实实现由 B / E 提供。"""

    def __init__(self, cards=CARDS):
        self.cards = cards

    def backend(self):
        by_id = {card.dish_id: card for card in self.cards}
        return turn.Backend(
            pool=lambda stack: [c for c in self.cards if _safe(c, stack)],
            slot_check=lambda slot, stack: slot.recipe_id in by_id and _safe(by_id[slot.recipe_id], stack),
            recipes=by_id.get,
        )


def _run(utterances, backend=None):
    backend = backend or FakeBackend().backend()
    stack, results = None, []
    for text in utterances:
        result = turn.advance(stack, text, backend, session_id="s-turn", trace_id="t", now=NOW)
        stack = result.stack
        results.append(result)
    return results


def _names(result):
    return [s.dish_name for s in result.plan.slots]


def test_first_turn_composes_plan_from_filtered_pool():
    (r,) = _run(["我对花生过敏，两个人吃晚饭"])

    assert r.route.intent is Intent.CONSTRAINT_APPEND
    assert r.stack.meta.turn == 1
    assert "花生" in r.stack.hard.allergens
    assert len(r.plan.slots) == 3
    assert "花生炖猪蹄" not in _names(r)
    assert r.stack.plan_versions == [r.plan]


def test_vague_first_turn_still_gives_full_plan():
    """D1 任务卡 D3①：模糊追问不反问，照默认值出完整方案。"""
    (r,) = _run(["今晚吃啥"])
    assert r.route.intent is Intent.CLARIFY
    assert len(r.plan.slots) == 3


def test_acceptance_swap_reject_then_back():
    """D1 任务卡 D2 验收：同一段对话里连续说「换一道」「不要这道」「算了按刚才那样」。"""
    first, swap, reject, back = _run(["两个人吃晚饭", "换一道", "不要这道", "算了按刚才那样"])

    assert _names(first) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤"]

    # 换一道：没说哪道，换最后一道，同类优先，并说明换的是哪道。
    assert swap.route.intent is Intent.PARTIAL_REPLACE
    assert _names(swap) == ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜排骨汤"]
    assert swap.changed_slots == ("slot-3",)
    assert swap.notes == ("换掉的是「番茄蛋汤」；想换别的，说一下菜名就行。",)

    # 不要这道：指刚换上的冬瓜排骨汤，不碰其他菜。
    assert reject.route.intent is Intent.PARTIAL_REPLACE
    assert _names(reject) == ["清蒸鲈鱼", "蒜蓉西兰花", "紫菜豆腐汤"]
    assert reject.changed_slots == ("slot-3",)

    # 算了按刚才那样：回到上一版，那之后拉黑的冬瓜排骨汤放出来。
    assert back.route.intent is Intent.ROLLBACK
    assert _names(back) == ["清蒸鲈鱼", "蒜蓉西兰花", "冬瓜排骨汤"]
    assert [v.version for v in back.stack.plan_versions] == [1, 2, 3, 4]
    assert [e.target for e in back.stack.exclusions] == ["番茄蛋汤"]
    assert back.stack.meta.turn == 4


def test_hard_constraint_added_later_replaces_violating_dish():
    first, later = _run(["两个人吃晚饭", "我对鱼过敏"])
    assert "清蒸鲈鱼" in _names(first)
    assert "清蒸鲈鱼" not in _names(later)
    assert later.changed_slots == ("slot-1",)


ONE_SOUP = [
    RecipeCard(dish_id="h1", name="清蒸鲈鱼", role="热菜"),
    RecipeCard(dish_id="h2", name="蒜蓉西兰花", role="热菜"),
    RecipeCard(dish_id="s1", name="番茄蛋汤", role="汤羹", allergens=["鸡蛋"]),
    RecipeCard(dish_id="h3", name="清炒菜心", role="热菜"),
]


def _backend(cards):
    by_id = {c.dish_id: c for c in cards}
    return turn.Backend(
        pool=lambda stack: [c for c in cards if _safe(c, stack)],
        slot_check=lambda slot, stack: _safe(by_id[slot.recipe_id], stack),
        recipes=by_id.get,
    )


def test_replacement_never_crosses_to_another_role():
    """换菜按角色精确匹配：唯一的汤被过敏原滤掉后，不拿热菜顶进「汤羹」槽位，去掉并说明。"""
    first, later = _run(["两个人吃晚饭", "我对鸡蛋过敏"], _backend(ONE_SOUP))
    assert _names(first) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤"]
    assert _names(later) == ["清蒸鲈鱼", "蒜蓉西兰花"]
    assert later.notes == ("「番茄蛋汤」不符合您新补充的要求，暂时没有合适的替换，先去掉了。",)


def test_added_slot_without_role_plan_accepts_any_role():
    """菜数增加又没有 role_plan 时，新槽位记为「其他」，不限角色，照样能补上热菜。"""
    first, more = _run(["两个人吃晚饭", "来四道菜"], _backend(ONE_SOUP))
    assert len(first.plan.slots) == 3
    assert _names(more) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤", "清炒菜心"]


def test_added_slot_takes_dish_role_and_can_be_replaced_later():
    """补进「其他」槽位的菜记成自己的角色；之后它违反过敏原，照样能换成同角色的菜。"""
    cards = [
        RecipeCard(dish_id="h1", name="清蒸鲈鱼", role="热菜"),
        RecipeCard(dish_id="h2", name="蒜蓉西兰花", role="热菜"),
        RecipeCard(dish_id="s1", name="番茄蛋汤", role="汤羹"),
        RecipeCard(dish_id="h3", name="花生炒菜心", role="热菜", allergens=["花生"]),
        RecipeCard(dish_id="h4", name="清炒豆苗", role="热菜"),
    ]
    _, more, later = _run(["两个人吃晚饭", "来四道菜", "我对花生过敏"], _backend(cards))
    assert more.plan.slots[-1].dish_name == "花生炒菜心"
    assert more.plan.slots[-1].role == "热菜"
    assert _names(later) == ["清蒸鲈鱼", "蒜蓉西兰花", "番茄蛋汤", "清炒豆苗"]


def test_no_candidates_gives_note_instead_of_error():
    backend = FakeBackend(cards=[]).backend()
    (r,) = _run(["两个人吃晚饭"], backend)
    assert r.plan is None
    assert r.notes == (turn.NO_DISH_NOTE,)


def test_rebuild_replays_history_to_same_state():
    """无状态重建：重放历史得到的栈和逐轮在线得到的一致，只是来源标记不同。"""
    history = ["我对鱼过敏，两个人吃晚饭", "换一道", "不要这道"]
    online = _run(history)[-1].stack

    rebuilt = turn.rebuild(
        history, FakeBackend().backend(), session_id="s-turn", trace_id="t", now=NOW
    )

    assert rebuilt.meta.source_mode == "rebuilt_from_messages"
    assert rebuilt.model_dump(exclude={"meta"}) == online.model_dump(exclude={"meta"})
    assert rebuilt.meta.turn == online.meta.turn == 3


def test_rebuild_without_history_returns_none():
    assert turn.rebuild([], FakeBackend().backend(), session_id="s", trace_id="t", now=NOW) is None


def test_hot_slot_replacement_stays_in_hot_candidate_pool():
    from solver.schema import PlanSlot

    cards = [
        RecipeCard(dish_id="cold", name="凉拌黄瓜", role="凉菜"),
        RecipeCard(dish_id="hot", name="清炒菜心", role="热菜"),
    ]
    backend = FakeBackend(cards=cards).backend()
    stack = _run(["晚饭"], backend)[0].stack
    slot = PlanSlot(
        slot_id="slot-hot", role="热菜", dish_name="旧热菜", recipe_id="old",
        source="library", content_hash="old", servings=1,
    )
    assert [c.recipe.dish_id for c in turn.sources(backend).candidates(slot, stack)] == ["hot"]


# ── 菜数口径、第一版方案的正向诉求、「四菜一汤」凑不齐 ──────────────────

NOODLE_CARDS = [
    RecipeCard(dish_id="h1", name="清蒸鲈鱼", role="热菜"),
    RecipeCard(dish_id="h2", name="蒜蓉西兰花", role="热菜"),
    RecipeCard(dish_id="s1", name="冬瓜排骨汤", role="汤羹"),
    RecipeCard(
        dish_id="m1",
        name="葱油拌面",
        role="主食",
        ingredients=[Ingredient(name="面条", normalized="面条")],
    ),
    RecipeCard(dish_id="h3", name="清炒菜心", role="热菜"),
]


def test_breakfast_defaults_to_fewer_dishes():
    (r,) = _run(["帮我想个早餐"])
    assert len(r.plan.slots) == 2


def test_first_plan_honors_wish_same_as_later_turn():
    """一句话说完「晚饭想吃面」和分两轮说，结果一样：第一版方案也检查正向诉求。"""
    backend = _backend(NOODLE_CARDS)
    (once,) = _run(["晚饭想吃面"], backend)
    _, later = _run(["晚饭", "想吃面"], backend)
    assert "葱油拌面" in _names(once)
    assert _names(once) == _names(later)


def test_more_people_adds_dishes_same_as_saying_it_first():
    """2 人改 4 人：没说过菜数时按默认值补到 4 道，和第一轮就说 4 人一样。"""
    backend = _backend(NOODLE_CARDS)
    _, more = _run(["两个人吃晚饭", "改成四个人"], backend)
    (direct,) = _run(["四个人吃晚饭"], backend)
    assert len(more.plan.slots) == len(direct.plan.slots) == 4
    assert "unresolved.2" not in more.stack.provenance


def test_add_one_dish_never_shrinks_plan():
    """自拟用例 S2：「再加一道菜」曾被当成总共 1 道，把 3 道菜砍成 1 道。"""
    _, more = _run(["三个人吃午饭", "再加一道菜"], _backend(NOODLE_CARDS))
    assert len(more.plan.slots) == 4


def test_role_plan_that_cannot_be_filled_falls_back_to_plain_dishes():
    """卡片没有角色时「四菜一汤」一道都凑不出：不给空方案，按 5 道菜出并说明。"""
    cards = [RecipeCard(dish_id=f"x{i}", name=f"家常菜{i}") for i in range(6)]
    (r,) = _run(["想做个四菜一汤"], FakeBackend(cards=cards).backend())
    assert len(r.plan.slots) == 5
    notes = [c.resolution_note for c in r.stack.conflicts]
    assert notes == ["菜谱库里凑不齐热菜4道、汤羹1道，先按5道菜给出方案，没有区分菜和汤。"]


def test_routed_replace_is_not_recorded_as_unresolved():
    _, swapped = _run(["两个人吃晚饭", "把蒜蓉西兰花换掉"])
    assert swapped.route.intent is Intent.PARTIAL_REPLACE
    assert "unresolved.2" not in swapped.stack.provenance
