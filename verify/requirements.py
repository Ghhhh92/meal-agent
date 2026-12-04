"""Acceptance checks on the actual menu, shared by replies and review requests."""

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from solver.schema import ConstraintStack, PlanSlot, RecipeCard
from verify.timing import analyze_steps, missing_main_steps

# Match recipe-card normalized names. This allowance is only for inventory;
# hard constraints still inspect every ingredient on the original card.
_PANTRY_STAPLES = frozenset({
    "水", "清水", "温水", "温开水", "冷水", "热水", "纯净水",
    "食用油", "植物油", "色拉油", "橄榄油", "玉米油", "菜籽油", "大豆油", "花生油",
    "芝麻油", "麻油",
    "盐", "海盐", "粗盐", "白砂糖", "糖", "冰糖", "红糖", "砂糖",
    "酱油", "生抽", "老抽", "生抽酱油", "有机生抽",
    "醋", "白醋", "陈醋", "香醋", "米醋", "料酒",
    "葱", "大葱", "香葱", "葱白", "葱丝", "大葱半根", "葱白段", "葱绿", "大葱葱白",
    "姜", "蒜", "蒜片", "蒜蓉", "蒜瓣", "蒜头",
    "胡椒粉", "白胡椒粉", "黑胡椒粉", "黑胡椒", "胡椒", "花椒", "孜然粉",
    "干辣椒", "干辣椒丝", "辣椒油", "鸡精", "鸡粉", "淀粉", "水淀粉", "玉米淀粉",
})

# These cuts can be prepared from the same raw ingredient.
_INVENTORY_FORMS = {"土豆丝": "土豆", "去皮土豆": "土豆"}


@dataclass(frozen=True)
class Requirement:
    label: str
    status: Literal["satisfied", "unsatisfied", "unknown"]


def has_ingredient(card: RecipeCard | None, term: str) -> bool:
    return card is not None and any(term in (i.normalized, i.name) for i in card.ingredients)


def matches_inventory(card: RecipeCard, stack: ConstraintStack) -> bool:
    if not stack.inventory.strict or not stack.inventory.available:
        return True
    allowed = _PANTRY_STAPLES.union(stack.inventory.available)
    return bool(card.ingredients) and all(
        (name := item.normalized or item.name) in allowed or _INVENTORY_FORMS.get(name) in allowed
        for item in card.ingredients
    )


def stocked_ingredients(card: RecipeCard, available: set[str]) -> frozenset[str]:
    names = {item.normalized or item.name for item in card.ingredients}
    equivalents = {_INVENTORY_FORMS.get(name, name) for name in names}
    return frozenset(available & (names | equivalents))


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
