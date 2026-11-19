"""真实候选菜后端：B 的检索（retrieval/pool）+ E 的硬约束过滤（verify/hard_filter）。

api/app.py 和 api/mock_server.py 启动时调用 install()，装进 pipeline.BACKEND。

过敏原、忌口、禁用标签、临床禁忌只认 verify.violations_for_card 一个判定：
出方案前过滤候选池（pool）和改菜时逐道复查（slot_check）走的是同一份代码，不在这里另写。
"""

import logging
from collections.abc import Mapping, Sequence
from functools import cache

from api import pipeline
from dialog import turn
from gen.supplement import can_use_supplement, recipe_options
from retrieval import pool as retrieval
from solver.schema import ConstraintStack, PlanSlot, RecipeCard
from verify import filter_candidates, violations_for_card
from verify.requirements import matches_inventory
from verify.timing import analyze_steps

log = logging.getLogger(__name__)


def build() -> turn.Backend:
    return turn.Backend(pool=candidates, slot_check=slot_ok, recipes=lookup)


def install() -> turn.Backend | None:
    """装进 pipeline.BACKEND，并预读菜谱卡片，免得第一个请求现读 2000 张卡片拖慢首 Token。

    装不上**不抛异常**：卡片文件损坏、字段与契约不符时，退回骨架响应也比进程起不来强。
    崩在启动阶段 = 整场比赛没有可访问的 API（架构 v1.0 §0 红线 R3：0 分来自超时和报错，
    不来自答案不完美）。返回 None 表示没装上；pipeline.BACKEND 才是唯一开关，
    失败时不动它，避免把已经装好的后端覆盖掉。
    """
    try:
        _cards_by_id()
        backend = build()
    except Exception:
        log.exception("菜谱卡片读取或后端构建失败，降级为骨架响应（接口继续可用）")
        return None
    pipeline.BACKEND = backend
    return backend


def candidates(stack: ConstraintStack) -> Sequence[RecipeCard]:
    """按相关度排好序、且通过全部硬约束的候选菜。"""
    cards = filter_candidates(retrieval.candidates(stack), stack)
    if not stack.time_budget.prep_ahead_ok:
        cards = [card for card in cards if not analyze_steps(tuple(card.steps)).prep_ahead_required]
    return [card for card in cards if matches_inventory(card, stack)]


def slot_ok(slot: PlanSlot, stack: ConstraintStack) -> bool:
    """方案里这道菜在当前条件下还能不能留。库里查不到的菜不能留：留着就是幻觉。"""
    card = lookup(slot.recipe_id)
    if slot.source == "generated":
        return card is not None and can_use_supplement(card, stack)
    return (
        slot.recipe_id in _cards_by_id()
        and card is not None
        and matches_inventory(card, stack)
        and not violations_for_card(card, stack.hard)
        and (stack.time_budget.prep_ahead_ok or not analyze_steps(tuple(card.steps)).prep_ahead_required)
    )


def lookup(recipe_id: str) -> RecipeCard | None:
    return _cards_by_id().get(recipe_id) or recipe_options().get(recipe_id)


@cache
def _cards_by_id() -> Mapping[str, RecipeCard]:
    # 和检索共用 retrieval/pool 已缓存的卡片，不再读一遍盘。
    # TODO(D)：请 B 在 retrieval/pool 暴露公开的取全量卡片函数，换掉这里的私有调用。
    return {card.dish_id: card for card in retrieval._load_cards()}
