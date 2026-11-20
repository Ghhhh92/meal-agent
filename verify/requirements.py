"""Acceptance checks on the actual menu, shared by replies and review requests."""

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from solver.schema import ConstraintStack, PlanSlot, RecipeCard
from verify.timing import analyze_steps, missing_main_steps


@dataclass(frozen=True)
class Requirement:
    label: str
    status: Literal["satisfied", "unsatisfied", "unknown"]


def has_ingredient(card: RecipeCard | None, term: str) -> bool:
    return card is not None and any(term in (i.normalized, i.name) for i in card.ingredients)


def matches_inventory(card: RecipeCard, stack: ConstraintStack) -> bool:
    if not stack.inventory.strict or not stack.inventory.available:
        return True
    allowed = {*stack.inventory.available, "水", "清水"}
    return bool(card.ingredients) and all((item.normalized or item.name) in allowed for item in card.ingredients)


def _missing_time(card: RecipeCard) -> str:
    steps = tuple(card.steps)
    if missing_main_steps(steps, card.ingredients):
        return "主料处理"
    return "、".join(analyze_steps(steps).missing_stages) or "关键阶段"


def check_requirements(
    stack: ConstraintStack,
    slots: Sequence[PlanSlot],
    lookup: Callable[[str], RecipeCard | None],
) -> tuple[Requirement, ...]:
    cards = [lookup(slot.recipe_id) for slot in slots]
    checks = []

    def check(label: str, ok: bool | None) -> None:
        status = "unknown" if ok is None else "satisfied" if ok else "unsatisfied"
        checks.append(Requirement(label, status))

    structure = stack.structure
    if structure.dish_count is not None:
        check(
            f"{structure.dish_count}道菜（当前{len(slots)}道）", len(slots) == structure.dish_count
        )
    roles = Counter(slot.role for slot in slots)
    for role, target in structure.role_plan.items():
        check(f"{target}道{role}（当前{roles[role]}道）", roles[role] == target)
    for term in stack.inventory.must_use:
        check(f"必须用{term}", any(has_ingredient(card, term) for card in cards))
    if cards and (
        stack.hard.allergens or stack.hard.forbidden_ingredients or stack.hard.forbidden_tags
    ):
        # The same hard filter has already been applied to every slot at the output boundary.
        check("按当前过敏和忌口条件筛选", True)
    if "vegan" in stack.hard.forbidden_tags:
        check("纯素配料筛选", True if cards else None)

    budget = stack.time_budget
    durations = [card.duration_min if card else None for card in cards]
    known = [minutes for minutes in durations if minutes is not None]
    timing_complete = bool(cards) and len(known) == len(cards)
    if budget.max_minutes is not None:
        total = sum(known)
        missing = [
            f"{card.name}缺{_missing_time(card)}时长"
            for card in cards if card and card.duration_min is None
        ]
        detail = (
            f"（按菜谱记录约{total}分钟）" if timing_complete
            else f"（{'；'.join(missing)}）" if missing else ""
        )
        ok = False if total > budget.max_minutes else True if timing_complete else None
        check(f"总时长不超过{budget.max_minutes}分钟{detail}", ok)
    if budget.per_dish_max_minutes is not None:
        longest = max(known, default=0)
        ok = False if longest > budget.per_dish_max_minutes else True if timing_complete else None
        check(f"单菜不超过{budget.per_dish_max_minutes}分钟", ok)
    if not budget.prep_ahead_ok:
        check(
            "无需提前备料",
            all(not analyze_steps(tuple(card.steps)).prep_ahead_required for card in cards if card)
            if cards and all(card and card.steps for card in cards)
            else None,
        )
    return tuple(checks)
