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
from dataclasses import dataclass, replace
from typing import Any

from dialog import constraint, dishes, patch
from dialog.router import Intent, Route, route
from solver.compose import compose_plan
from solver.schema import (
    Conflict,
    ConstraintStack,
    GlobalMetrics,
    NutritionMember,
    PlanSlot,
    PlanVersion,
    RecipeCard,
    ScoredRecipe,
    SourceMode,
)
from solver.scoring import score_candidates
from verify.diet import diet_violation, load_diet_classes
from verify.requirements import Requirement, check_requirements, has_ingredient

# 当前约束栈下可选的全部菜：已经过硬约束过滤，顺序即检索给出的相关度顺序。
CandidatePool = Callable[[ConstraintStack], Sequence[RecipeCard]]

NO_DISH_NOTE = "菜谱库里暂时没有同时满足这些条件的菜，可以放宽一个条件再试试。"
# router 已经认出的换菜、否定、回溯：这类话抽不到条件是正常的，不记进未解析。
_ROUTED = frozenset({Intent.PARTIAL_REPLACE, Intent.PLAN_REJECT, Intent.ROLLBACK, Intent.CHECK})


# (本轮解析结果, 当前方案菜名) -> 模型兜底追加的条件
ConstraintInference = Callable[[constraint.ConstraintPatch, tuple[str, ...]], tuple[constraint.Found, ...]]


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
    requirements: tuple[Requirement, ...] = ()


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
    infer_preference: Callable[[constraint.ConstraintPatch], constraint.Found | None] | None = None,
    nutrition_members: list[NutritionMember] | None = None,
    infer_constraints: ConstraintInference | None = None,
) -> TurnResult:
    """走完一轮。stack 为 None 表示新会话；profile_id 和 source_mode 只在新建栈时用。

    infer_constraints 给规则没听懂的分句兜底（gen/understanding），只能追加过敏、忌口或必用食材，
    不会删掉已有的硬约束。
    """
    if stack is None:
        stack = constraint.initial_stack(
            profile_id, session_id=session_id, trace_id=trace_id, now=now, source_mode=source_mode
        )
        turn = stack.meta.turn
    else:
        turn = stack.meta.turn + 1

    if nutrition_members is not None:
        stack = stack.model_copy(deep=True)
        stack.nutrition_members = nutrition_members
        _merge_member_profiles(stack)
    current = stack.plan_versions[-1].slots if stack.plan_versions else []
    r = route(utterance, [s.dish_name for s in current])
    parsed = constraint.extract(utterance)
    if stack.allergy_unconfirmed and not parsed.found and not parsed.allergy_unconfirmed:
        clarification = constraint.extract(f"过敏原：{utterance}")
        if clarification.found and not clarification.allergy_unconfirmed:
            parsed = clarification
    if (infer_preference is not None and r.intent is Intent.CONSTRAINT_APPEND
            and (inferred := infer_preference(parsed))):
        parsed = replace(
            parsed, found=(*parsed.found, inferred),
            unresolved=tuple(clause for clause in parsed.unresolved if clause != inferred.clause),
        )
    if infer_constraints is not None and r.intent is Intent.CONSTRAINT_APPEND and parsed.unresolved:
        extra = infer_constraints(parsed, tuple(s.dish_name for s in current))
        if extra:
            clauses = {item.clause for item in extra}
            parsed = replace(
                parsed, found=(*parsed.found, *extra),
                unresolved=tuple(clause for clause in parsed.unresolved if clause not in clauses),
            )
    after = constraint.merge(stack, parsed, turn=turn, now=now, routed=r.intent in _ROUTED)
    after.meta.trace_id = trace_id
    after.allergy_unconfirmed = parsed.allergy_unconfirmed or (
        stack.allergy_unconfirmed and not any(item.path == "hard.allergens" for item in parsed.found)
    )
    if after.nutrition_members and after.structure.people_source == "inferred_default":
        after.structure.people = len(after.nutrition_members)
    if after.allergy_unconfirmed:
        return TurnResult(
            after, replace(r, intent=Intent.CLARIFY), None,
            notes=("请列出所有需要避开的过敏食材，确认后再安排菜品。",),
        )
    if parsed.unknown_must_use:
        terms = "、".join(f"「{term}」" for term in parsed.unknown_must_use)
        return TurnResult(
            after, replace(r, intent=Intent.CLARIFY), None,
            notes=(f"菜谱库未识别到必用食材{terms}，请确认名称或换一种食材。",),
        )
    clarify = (r.intent is Intent.CLARIFY and bool(utterance.strip()) and not after.asked_meal_details
               and (not after.nutrition_members or after.structure.meal_slot == "未指定"))
    if clarify:
        after.asked_meal_details = True

    if not utterance.strip():
        current_plan = after.plan_versions[-1] if after.plan_versions else None
        result = TurnResult(after, r, current_plan, notes=("您想安排哪一餐、几个人吃？有忌口也可以一起告诉我。",))
        return _review(result, backend)
    if r.intent is Intent.CHECK:
        plan = after.plan_versions[-1] if after.plan_versions else None
        note = "已按当前条件核对方案。" if plan else "目前没有可以核对的方案。您想安排哪一餐？"
        reviewed = _review(TurnResult(after, r, plan, notes=(note,)), backend)
        if reviewed.plan:
            reviewed = replace(
                reviewed, notes=(*reviewed.notes, *_review_details(reviewed.plan, utterance, backend, after))
            )
        return reviewed
    if not stack.plan_versions:
        if r.intent is Intent.ROLLBACK:
            return TurnResult(after, r, None, notes=("目前还没有可以恢复的方案。您想先安排哪一餐？",))
        result = _review(_first_plan(after, r, backend), backend)
        if clarify:
            people = after.structure.people
            needs_people = after.structure.people_source == "inferred_default" and not after.nutrition_members
            question = "这顿几个人吃？" if needs_people else "想安排哪一餐？"
            result = replace(result, notes=(f"{question} 先按{people}人暂定。", *result.notes))
        return result
    result = patch.apply(r, stack, after, utterance, sources(backend))
    return _review(TurnResult(result.stack, r, result.plan, result.changed_slots, result.notes), backend)


def _merge_member_profiles(stack: ConstraintStack) -> None:
    priority = {"normal": 0, "high": 1, "low": 2, "strict_low": 3}
    for member in stack.nutrition_members:
        if member.profile_id is None:
            continue
        profile = constraint.initial_stack(
            member.profile_id, session_id=stack.meta.session_id, trace_id=stack.meta.trace_id,
            now=stack.meta.updated_at,
        ).hard
        for key in ("allergens", "allergen_source", "forbidden_ingredients", "forbidden_tags", "religious"):
            values = dict.fromkeys([*getattr(stack.hard, key), *getattr(profile, key)])
            setattr(stack.hard, key, list(values))
        for dim, level in profile.clinical.items():
            if priority[level] > priority[stack.hard.clinical.get(dim, "normal")]:
                stack.hard.clinical[dim] = level
                source = profile.clinical_source.get(dim)
                if source:
                    stack.hard.clinical_source[dim] = source


def _review(result: TurnResult, backend: Backend) -> TurnResult:
    stack, plan = result.stack, result.plan
    if plan is None:
        return replace(result, requirements=check_requirements(stack, (), backend.recipes))

    slots = [slot for slot in plan.slots if backend.slot_check(slot, stack)]
    notes = list(result.notes)
    removed = [slot.dish_name for slot in plan.slots if slot not in slots]
    if removed:
        notes.append(f"已移除不符合当前硬约束的菜：{'、'.join(removed)}。")
    missing = [
        term for term in stack.inventory.must_use
        if not any(has_ingredient(backend.recipes(slot.recipe_id), term) for slot in slots)
    ]
    if missing and slots and result.route.intent in (Intent.ROLLBACK, Intent.PLAN_REJECT, Intent.CHECK):
        slots, repair_notes = patch.satisfy_wants(stack, slots, sources(backend))
        slots = [slot for slot in slots if backend.slot_check(slot, stack)]
        notes.extend(repair_notes)
    if slots != plan.slots:
        if plan.turn == stack.meta.turn:
            plan = plan.model_copy(update={"slots": slots, "global_metrics": GlobalMetrics()})
            stack.plan_versions[-1] = plan
        else:
            changed = patch._commit(stack, plan, slots, GlobalMetrics(), [])
            plan = changed.plan
        changed_ids = (*result.changed_slots, *(slot.slot_id for slot in plan.slots))
        result = replace(result, plan=plan, changed_slots=tuple(dict.fromkeys(changed_ids)))
    return replace(
        result, notes=tuple(notes), requirements=check_requirements(stack, plan.slots, backend.recipes)
    )


def fill_library_gap(
    result: TurnResult,
    backend: Backend,
    build: Callable[[ConstraintStack, Sequence[RecipeCard], Sequence[str | None]], Sequence[RecipeCard]],
) -> TurnResult:
    no_restorable_dishes = (
        result.route.intent is Intent.ROLLBACK and result.plan is not None and not result.plan.slots
    )
    if result.route.intent is not Intent.CONSTRAINT_APPEND and not no_restorable_dishes:
        return result
    stack, before = result.stack, result.plan
    quotas = stack.structure.role_plan
    slots = list(before.slots) if before else []
    roles: list[str | None] = []
    if quotas:
        used = dict.fromkeys(quotas, 0)
        kept = []
        for slot in slots:
            if slot.role in quotas and used[slot.role] < quotas[slot.role]:
                used[slot.role] += 1
                kept.append(slot)
        for role, count in quotas.items():
            roles.extend([role] * min(4, count - used[role]))
    else:
        kept = slots
        count = dishes.explicit_count(stack.structure) or dishes.default_count(stack.structure)
        roles = [None] * min(4, max(0, count - len(kept)))
    if not roles:
        return result
    # Keep a useful role fallback unless a supplement can cover all the removed slots.
    cards = [backend.recipes(slot.recipe_id) for slot in kept]
    if any(card is None for card in cards):
        return result
    supplements = build(stack, cards, roles)
    additions = [
        PlanSlot(
            slot_id=f"generated-{card.dish_id}", recipe_id=card.dish_id, dish_name=card.name,
            role=card.role, source="generated", content_hash=card.dish_id,
            servings=stack.structure.people,
        )
        for card in supplements
    ]
    if not additions or any(not backend.slot_check(slot, stack) for slot in additions):
        return result
    if len(kept) != len(slots) and len(additions) < len(roles):
        return result
    final = [*kept, *additions]
    if before and before.turn != stack.meta.turn:
        plan = patch._commit(stack, before, final, GlobalMetrics(), []).plan
    elif before:
        plan = before.model_copy(update={"slots": final, "global_metrics": GlobalMetrics()})
        stack.plan_versions[-1] = plan
    else:
        plan = PlanVersion(version=1, turn=stack.meta.turn, slots=final)
        stack.plan_versions = [plan]
    if len(additions) >= len(roles):
        stack.conflicts = [
            item for item in stack.conflicts if not (
                item.detected_at_turn == stack.meta.turn
                and item.conflict_id.startswith(("dialog-role-fallback:", "solver-shortage:"))
            )
        ]
    notes = tuple(note for note in result.notes if note != NO_DISH_NOTE)
    return replace(
        result, plan=plan, changed_slots=(*result.changed_slots, *(slot.slot_id for slot in additions)),
        notes=(*notes, "菜谱库未凑齐，已用标注「新拟」的菜补位，可点菜卡查看配料和做法。"),
        requirements=check_requirements(stack, plan.slots, backend.recipes),
    )


_REASON_LABELS = {
    "match:meal_slot": "菜谱有对应餐次标签",
    "match:cuisine": "菜谱标签符合菜系偏好",
    "match:texture": "菜谱做法或标签符合口感偏好",
    "match:efficacy": "菜谱标签对应您提到的饮食偏好",
}


def _review_details(plan: PlanVersion, utterance: str, backend: Backend, stack: ConstraintStack) -> list[str]:
    notes = []
    if any(word in utterance for word in ("配料", "动物性", "纯素", "蚝油")):
        vegan = load_diet_classes()["vegan"]
        for index, slot in enumerate(plan.slots, start=1):
            card = backend.recipes(slot.recipe_id)
            evidence = diet_violation(card, vegan) if card else "缺少菜谱记录"
            notes.append(f"第{index}道配料核对：{evidence or '菜谱记录未发现动物性配料'}。")
    if "为什么" in utterance:
        reasons = []
        for index, slot in enumerate(plan.slots, start=1):
            card = backend.recipes(slot.recipe_id)
            matched = [term for term in stack.inventory.must_use if has_ingredient(card, term)]
            if matched:
                reasons.append(f"「{slot.dish_name}」的配料含您指定的{'、'.join(matched)}。")
                continue
            evidence = [_REASON_LABELS[key] for key in slot.reason_codes if key in _REASON_LABELS]
            if evidence:
                reasons.append(f"推荐第{index}道「{slot.dish_name}」：{'、'.join(evidence)}。")
        notes.extend(reasons[:2] or ["当前菜谱没有足够证据说明它符合某项具体偏好。"])
    if "时间安排" in utterance:
        cards = [backend.recipes(slot.recipe_id) for slot in plan.slots]
        if cards and all(card is not None and card.duration_min is not None for card in cards):
            parts = [f"第{index}道约{card.duration_min}分钟" for index, card in enumerate(cards, start=1)]
            notes.append(f"按菜谱记录依次预留：{'、'.join(parts)}。这是按步骤顺序估算的时间。")
        else:
            notes.append("部分菜谱缺少完整时长，暂时无法给出可靠的逐道时间安排。")
    return notes


def rebuild(
    utterances: Sequence[str],
    backend: Backend,
    *,
    session_id: str,
    trace_id: str,
    now: str,
    profile_id: Any = None,
    infer_constraints: ConstraintInference | None = None,
) -> ConstraintStack | None:
    """会话栈丢了（过期、重启、评测脚本不传会话 ID）时，按顺序重放历史用户消息重建。

    utterances 只放本轮之前的用户消息；没有历史时返回 None，本轮按新会话处理。
    infer_constraints 与 advance 相同：模型兜底识别的过敏和忌口在重放时也要保留。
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
            infer_constraints=infer_constraints,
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
    budget = view.time_budget
    if budget.per_dish_max_minutes is not None:
        feasible = [
            item for item in scored
            if item.recipe.duration_min is not None
            and item.recipe.duration_min <= budget.per_dish_max_minutes
        ]
        if feasible:
            scored = feasible
    meal = compose_plan(scored, view, version=1)
    conflicts = meal.conflicts
    if not meal.slots and structure.role_plan and scored:
        # 「四菜一汤」一个角色都凑不齐时整桌为空，等于阻塞（契约 §5.1）。按同样的菜数不分角色出，并说明。
        loose = stack.model_copy(
            update={"structure": structure.model_copy(update={"role_plan": {}})}
        )
        meal = compose_plan(scored, loose, version=1)
        view = loose
        conflicts = [*stack.conflicts, _role_fallback(stack, len(meal.slots))]
    total_limit = budget.max_minutes
    if meal.slots and total_limit is not None and (
        meal.global_metrics.total_minutes is None or meal.global_metrics.total_minutes > total_limit
    ):
        keep_roles = bool(view.structure.role_plan) or structure.meal_slot in ("午餐", "晚餐")
        fast = _fast_candidates(scored, meal.slots, keep_roles)
        if len(fast) == len(meal.slots) and sum(item.recipe.duration_min for item in fast) <= total_limit:
            meal = compose_plan(fast, view, version=1)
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


def _fast_candidates(
    scored: Sequence[ScoredRecipe], slots: Sequence[PlanSlot], keep_roles: bool
) -> list[ScoredRecipe]:
    known = sorted(
        (item for item in scored if item.recipe.duration_min is not None),
        key=lambda item: item.recipe.duration_min,
    )
    picked: list[ScoredRecipe] = []
    names: set[str] = set()
    for slot in slots:
        item = next(
            (item for item in known if item.recipe.name not in names and
             (not keep_roles or item.recipe.role == slot.role)),
            None,
        )
        if item is None:
            break
        picked.append(item)
        names.add(item.recipe.name)
    return picked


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
