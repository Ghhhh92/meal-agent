"""真实候选菜后端：B 的检索（retrieval/pool）+ E 的硬约束过滤（verify/hard_filter）。

api/app.py 和 api/mock_server.py 启动时调用 install()，装进 pipeline.BACKEND。

过敏原、忌口、禁用标签、临床禁忌只认 verify.violations_for_card 一个判定：
出方案前过滤候选池（pool）和改菜时逐道复查（slot_check）走的是同一份代码，不在这里另写。
"""

import logging
from collections.abc import Mapping, Sequence
from functools import cache

from api import pipeline
from dialog import constraint, turn
from gen.supplement import can_use_supplement, recipe_options
from retrieval import pool as retrieval
from solver.schema import ConstraintStack, PlanSlot, RecipeCard
from verify import filter_candidates, violations_for_card
from verify.requirements import matches_inventory
from verify.timing import analyze_steps

log = logging.getLogger(__name__)

# Reviewed against the fixed catalog. Role labels also occur on sauces and
# components (for example, 千岛沙拉酱 is classified as 凉菜).
_NON_DISH_IDS = frozenset({
    "r0039", "r0274", "r0337", "r0433", "r0466", "r0558", "r0559",
    "r0622", "r0650", "r0704", "r0736", "r0758", "r0789", "r0797",
    "r0878", "r0941", "r0983", "r1156", "r1228", "r1297", "r1322",
    "r1381", "r1416", "r1439", "r1534", "r1693", "r1796", "r1937",
})


def build() -> turn.Backend:
    return turn.Backend(pool=candidates, slot_check=slot_ok, recipes=lookup)


def install() -> turn.Backend | None:
    """装进 pipeline.BACKEND，并预读菜谱卡片，免得第一个请求现读 2000 张卡片拖慢首 Token。

    装不上**不抛异常**：卡片文件损坏或字段与契约不符时，API 继续提供安全兜底。
    崩在启动阶段 = 整场比赛没有可访问的 API（架构 v1.0 §0 红线 R3：0 分来自超时和报错，
    不来自答案不完美）。返回 None 表示没装上；pipeline.BACKEND 才是唯一开关，
    失败时不动它，避免把已经装好的后端覆盖掉。
    """
    try:
        if not _cards_by_id():
            raise ValueError("菜谱库没有可加载的卡片")
        constraint.load_data()
        backend = build()
    except Exception:
        log.exception("菜谱卡片读取或后端构建失败，降级为安全兜底（接口继续可用）")
        return None
    pipeline.BACKEND = backend
    return backend


def candidates(stack: ConstraintStack) -> Sequence[RecipeCard]:
    """按相关度排好序、且通过全部硬约束的候选菜。"""
    cards = filter_candidates(
        (card for card in retrieval.candidates(stack) if card.dish_id not in _NON_DISH_IDS),
        stack,
    )
    if not stack.time_budget.prep_ahead_ok:
        cards = [card for card in cards if not analyze_steps(tuple(card.steps)).prep_ahead_required]
    return [card for card in cards if matches_inventory(card, stack)]


def slot_ok(slot: PlanSlot, stack: ConstraintStack) -> bool:
    """方案里这道菜在当前条件下还能不能留。库里查不到的菜不能留：留着就是幻觉。"""
    card = lookup(slot.recipe_id)
    if slot.source == "generated":
        return card is not None and can_use_supplement(card, stack)
    return (
        slot.recipe_id not in _NON_DISH_IDS
        and slot.recipe_id in _cards_by_id()
        and card is not None
        and matches_inventory(card, stack)
        and not violations_for_card(card, stack.hard)
        and (stack.time_budget.prep_ahead_ok or not analyze_steps(tuple(card.steps)).prep_ahead_required)
    )


def lookup(recipe_id: str) -> RecipeCard | None:
    return _cards_by_id().get(recipe_id) or recipe_options().get(recipe_id)


@cache
def _cards_by_id() -> Mapping[str, RecipeCard]:
    return {card.dish_id: card for card in retrieval.load_cards()}
