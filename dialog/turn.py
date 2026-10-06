"""一轮对话怎么走：会话层每轮的总调度，api/pipeline 只调这里。

    取到上一轮的栈（没有就新建，或从历史消息重放重建）
    → router 判意图 → dialog/constraint 合并本句条件
    → 还没有方案：solver 出第一版（菜数口径见 dialog/dishes），再按 dialog/patch 的规则补正向诉求；
      已有方案：dialog/patch 只改受影响的槽位
    → 返回新栈，由调用方存回会话存储

候选菜和硬约束校验都从参数 Backend 传入：检索归 B（retrieval/），硬约束过滤与校验归 E（verify/）。
本模块不自己筛菜：过敏原的过滤只能有一份实现（D1 任务卡 E1），写在这里就成了第二份。

两条约定：

    1. 不阻塞（契约 §5.1、D1 任务卡 D3①）：听不懂、没条件，也照默认值出完整方案。
    2. 从历史消息重建时重放全部用户消息，而不是只取最近 6 轮：窗口外的过敏、忌口不能丢
       （contracts/api.md §3）。重放走的是和在线完全相同的路径，所以重建出的方案版本也一致。
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from dialog import constraint, dishes, patch
from dialog.router import Intent, Route, route
from solver.compose import compose_plan
from solver.schema import (
    Conflict,
    ConstraintStack,
    GlobalMetrics,
    PlanSlot,
    PlanVersion,
    RecipeCard,
    ScoredRecipe,
    SourceMode,
)
from solver.scoring import score_candidates

# 当前约束栈下可选的全部菜：已经过硬约束过滤，顺序即检索给出的相关度顺序。
CandidatePool = Callable[[ConstraintStack], Sequence[RecipeCard]]

NO_DISH_NOTE = "菜谱库里暂时没有同时满足这些条件的菜，可以放宽一个条件再试试。"
# router 已经认出的换菜、否定、回溯：这类话抽不到条件是正常的，不记进未解析。
_ROUTED = frozenset({Intent.PARTIAL_REPLACE, Intent.PLAN_REJECT, Intent.ROLLBACK})


@dataclass(frozen=True)
class Backend:
    pool: CandidatePool
    slot_check: patch.SlotCheck
    recipes: patch.RecipeLookup


@dataclass(frozen=True)
class TurnResult:
    stack: ConstraintStack
    route: Route
    # 当前生效的方案。一道能用的菜都没有时为 None，notes 里会说明。
    plan: PlanVersion | None
    changed_slots: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


def advance(
    stack: ConstraintStack | None,
    utterance: str,
    backend: Backend,
    *,
    session_id: str,
    trace_id: str,
    now: str,
    profile_id: Any = None,
    source_mode: SourceMode = "explicit",
) -> TurnResult:
    """走完一轮。stack 为 None 表示新会话；profile_id 和 source_mode 只在新建栈时用。"""
    if stack is None:
        stack = constraint.initial_stack(
            profile_id, session_id=session_id, trace_id=trace_id, now=now, source_mode=source_mode
        )
        turn = stack.meta.turn
    else:
        turn = stack.meta.turn + 1

    current = stack.plan_versions[-1].slots if stack.plan_versions else []
    r = route(utterance, [s.dish_name for s in current])
    after = constraint.update(stack, utterance, turn=turn, now=now, routed=r.intent in _ROUTED)
    after.meta.trace_id = trace_id

    if not stack.plan_versions:
        return _first_plan(after, r, backend)
    result = patch.apply(r, stack, after, utterance, sources(backend))
    return TurnResult(result.stack, r, result.plan, result.changed_slots, result.notes)


def rebuild(
    utterances: Sequence[str],
    backend: Backend,
    *,
    session_id: str,
    trace_id: str,
    now: str,
    profile_id: Any = None,
) -> ConstraintStack | None:
    """会话栈丢了（过期、重启、评测脚本不传会话 ID）时，按顺序重放历史用户消息重建。

    utterances 只放本轮之前的用户消息；没有历史时返回 None，本轮按新会话处理。
    """
    stack: ConstraintStack | None = None
    for text in utterances:
        stack = advance(
            stack,
            text,
            backend,
            session_id=session_id,
            trace_id=trace_id,
            now=now,
            profile_id=profile_id,
            source_mode="rebuilt_from_messages",
        ).stack
    return stack


def sources(backend: Backend) -> patch.Sources:
    """把整桌候选池转成 dialog/patch 要的按槽位取候选。"""

    def candidates(slot: PlanSlot, stack: ConstraintStack) -> list[ScoredRecipe]:
        pool = list(backend.pool(stack))
        # 换菜按角色精确匹配（contracts/recipe_card.md）：汤换汤、热菜换热菜。同类一道都没有就换不成，
        # 不拿别的角色顶上：原菜违反硬约束就去掉，否则保留原菜，两种都由 patch 说明。
        # 例外：菜数增加又没有 role_plan 时，patch 新开的空槽位记为「其他」，表示不限角色。
        if slot.recipe_id or slot.role != "其他":
            pool = [c for c in pool if c.role == slot.role]
        return score_candidates(pool, stack)

    return patch.Sources(candidates=candidates, slot_check=backend.slot_check, recipes=backend.recipes)


def _first_plan(stack: ConstraintStack, r: Route, backend: Backend) -> TurnResult:
    scored = score_candidates(list(backend.pool(stack)), stack)
    # 用户没说菜数时按 dialog/dishes 的默认值出菜，后面改人数、餐次时 patch 用同一份口径。
    # 默认值只放进交给 compose 的视图，不写进栈。
    structure = stack.structure
    view = stack
    if dishes.explicit_count(structure) is None:
        count = dishes.default_count(structure)
        view = stack.model_copy(update={"structure": structure.model_copy(update={"dish_count": count})})
    meal = compose_plan(scored, view, version=1)
    conflicts = meal.conflicts
    if not meal.slots and structure.role_plan and scored:
        # 「四菜一汤」一个角色都凑不齐时整桌为空，等于阻塞（契约 §5.1）。按同样的菜数不分角色出，并说明。
        loose = stack.model_copy(
            update={"structure": structure.model_copy(update={"role_plan": {}})}
        )
        meal = compose_plan(scored, loose, version=1)
        conflicts = [*stack.conflicts, _role_fallback(stack, len(meal.slots))]
    stack.conflicts = conflicts
    if not meal.slots:
        return TurnResult(stack, r, None, notes=(NO_DISH_NOTE,))
    slots, notes = patch.satisfy_wants(stack, list(meal.slots), sources(backend))
    plan = PlanVersion(
        version=1,
        turn=stack.meta.turn,
        slots=slots,
        global_metrics=meal.global_metrics if slots == meal.slots else GlobalMetrics(),
    )
    stack.plan_versions = [plan]
    return TurnResult(
        stack, r, plan, changed_slots=tuple(s.slot_id for s in plan.slots), notes=tuple(notes)
    )


def _role_fallback(stack: ConstraintStack, count: int) -> Conflict:
    wanted = "、".join(f"{role}{n}道" for role, n in stack.structure.role_plan.items())
    return Conflict(
        conflict_id=f"dialog-role-fallback:{stack.meta.turn}",
        kind="resource",
        parties=["structure.role_plan", "candidates.available"],
        detected_at_turn=stack.meta.turn,
        resolution="explained",
        resolution_note=f"菜谱库里凑不齐{wanted}，先按{count}道菜给出方案，没有区分菜和汤。",
        must_surface=True,
    )
