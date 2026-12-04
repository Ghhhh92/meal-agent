"""Role-aware composition and table balancing from already-filtered candidates."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from solver.schema import Conflict, ConstraintStack, GlobalMetrics, MealPlan, PlanSlot, ScoredRecipe
from verify.requirements import stocked_ingredients

DEFAULT_DISH_COUNT = 3


def _ratio_counts(target: str, count: int) -> tuple[int, int] | None:
    try:
        a, b = (int(part) for part in target.split(":"))
    except (TypeError, ValueError):
        return None
    if a < 0 or b < 0 or a + b == 0:
        return None
    first = (2 * count * a + a + b) // (2 * (a + b))
    return first, count - first


def _balance_plan(
    selected: list[ScoredRecipe],
    pool: list[ScoredRecipe],
    constraints: ConstraintStack,
) -> list[ScoredRecipe]:
    """Improve table ratios with same-role replacements, retaining rank on ties."""
    structure = constraints.structure
    strict_inventory = constraints.inventory.strict and bool(constraints.inventory.available)
    targets = [
        ("meat_veg", ("荤", "素"), structure.meat_veg_ratio),
        ("temp", ("冷", "热"), structure.cold_hot_ratio),
    ]
    counts = [
        (
            field, categories, _ratio_counts(ratio.target, len(selected)),
            ratio.tolerance if strict_inventory else 0,
        )
        for field, categories, ratio in targets
    ]

    def distance(items: list[ScoredRecipe]) -> int:
        return sum(
            max(
                0,
                abs(sum(getattr(item.recipe, field) == category for item in items) - wanted)
                - tolerance,
            ) ** 2
            for field, categories, target, tolerance in counts
            if target is not None
            for category, wanted in zip(categories, target, strict=True)
        )

    while selected:
        current = distance(selected)
        if current == 0:
            break
        best_key = None
        replacement = None
        for index, old in enumerate(selected):
            others = selected[:index] + selected[index + 1 :]
            names = {item.recipe.name for item in others}
            ids = {item.recipe.dish_id for item in others}
            for rank, new in enumerate(pool):
                if (
                    new.recipe.name in names
                    or new.recipe.dish_id in ids
                    or (structure.role_plan and new.recipe.role != old.recipe.role)
                ):
                    continue
                loss = distance([*others, new])
                if loss >= current:
                    continue
                key = (loss, old.score - new.score, rank, index)
                if best_key is None or key < best_key:
                    best_key = key
                    replacement = index, new
        if replacement is None:
            # Two coupled ratios can require changing two slots together.
            pair = None
            pair_key = None
            for left in range(len(selected)):
                for right in range(left + 1, len(selected)):
                    others = [item for i, item in enumerate(selected) if i not in (left, right)]
                    names = {item.recipe.name for item in others}
                    ids = {item.recipe.dish_id for item in others}
                    options = []
                    for index in (left, right):
                        groups: dict[tuple[str, str], list[tuple[int, ScoredRecipe]]] = {}
                        for rank, item in enumerate(pool):
                            card = item.recipe
                            if (
                                card.name in names
                                or card.dish_id in ids
                                or (
                                    structure.role_plan and card.role != selected[index].recipe.role
                                )
                            ):
                                continue
                            group = groups.setdefault((card.meat_veg, card.temp), [])
                            if len(group) < 3 and all(
                                card.name != old.recipe.name and card.dish_id != old.recipe.dish_id
                                for _, old in group
                            ):
                                group.append((rank, item))
                        options.append([entry for group in groups.values() for entry in group])
                    for rank_a, a in options[0]:
                        for rank_b, b in options[1]:
                            if (
                                a.recipe.name == b.recipe.name
                                or a.recipe.dish_id == b.recipe.dish_id
                            ):
                                continue
                            loss = distance([*others, a, b])
                            if loss >= current:
                                continue
                            key = (
                                loss,
                                selected[left].score + selected[right].score - a.score - b.score,
                                rank_a,
                                rank_b,
                                left,
                                right,
                            )
                            if pair_key is None or key < pair_key:
                                pair_key = key
                                pair = left, right, a, b
            if pair is None:
                break
            left, right, a, b = pair
            selected[left], selected[right] = a, b
            continue
        index, new = replacement
        selected[index] = new
    return selected


def compose_plan(
    candidates: Sequence[ScoredRecipe],
    constraints: ConstraintStack,
    *,
    version: int = 1,
) -> MealPlan:
    """Fill exact role quotas or a dish count without mutating the input stack.

    Same-name dishes cannot occur twice. Score ties preserve retrieval order.
    Table ratios are improved after filling slots, preserving role quotas.
    Shortages produce resource conflicts. Safety filtering belongs upstream.
    """
    structure = constraints.structure
    quotas = structure.role_plan
    if quotas:
        requests: list[str | None] = [
            role for role, count in quotas.items() for _ in range(max(0, count))
        ]
    else:
        count = structure.dish_count or max(DEFAULT_DISH_COUNT, min(structure.people, 6))
        requests = [None] * count
    pool = sorted(candidates, key=lambda item: item.score, reverse=True)
    pantry_meal = (
        constraints.inventory.strict and not quotas
        and structure.meal_slot in ("未指定", "午餐", "晚餐")
    )
    stock = set(constraints.inventory.available) if pantry_meal else set()
    styles = {
        item.recipe.dish_id: (
            stocked_ingredients(item.recipe, stock), frozenset(item.recipe.cook_method)
        )
        for item in pool
    } if stock else {}
    used_foods: set[str] = set()
    used_styles: set[tuple[frozenset[str], frozenset[str]]] = set()
    selected: list[ScoredRecipe] = []
    names: set[str] = set()
    ids: set[str] = set()
    shortages: Counter[str] = Counter()
    for role in requests:
        eligible = [
            c
            for c in pool
            if c.recipe.name not in names
            and c.recipe.dish_id not in ids
            and (role is None or c.recipe.role == role)
        ]
        if not eligible:
            shortages[role or "菜品"] += 1
            continue
        chosen = eligible[0]
        if styles:
            # Cover available main ingredients before repeating a similar preparation.
            # Menus with explicit role quotas keep their requested slot-by-slot selection.
            chosen = min(eligible, key=lambda item: (
                item.recipe.role == "甜点",
                -len(styles[item.recipe.dish_id][0] - used_foods),
                styles[item.recipe.dish_id] in used_styles,
                not {"午餐", "晚餐"}.intersection(item.recipe.raw_label),
            ))
            foods, methods = styles[chosen.recipe.dish_id]
            used_foods.update(foods)
            used_styles.add((foods, methods))
        selected.append(chosen)
        names.add(chosen.recipe.name)
        ids.add(chosen.recipe.dish_id)
    selected = _balance_plan(selected, pool, constraints)
    methods = {method for item in selected for method in item.recipe.cook_method}
    slots = [
        PlanSlot(
            slot_id=f"slot-{index}",
            role=item.recipe.role,
            dish_name=item.recipe.name,
            recipe_id=item.recipe.dish_id,
            source="library",
            content_hash=item.recipe.dish_id,
            servings=structure.people,
            reason_codes=list(item.reason_codes),
        )
        for index, item in enumerate(selected, start=1)
    ]
    conflicts = [c.model_copy(deep=True) for c in constraints.conflicts]
    # Empty pools already have a dedicated API fallback; avoid duplicate notices.
    if shortages and candidates:
        conflict_id = f"solver-shortage:{constraints.meta.turn}:{version}"
        note = (
            "当前符合条件的菜谱不足，缺少"
            + "、".join(f"{role}{count}道" for role, count in shortages.items())
            + "；先提供已满足的部分方案。"
        )
        shortage = Conflict(
            conflict_id=conflict_id,
            kind="resource",
            detected_at_turn=constraints.meta.turn,
            parties=[
                "structure.role_plan" if quotas else "structure.dish_count",
                "candidates.available",
            ],
            resolution="explained",
            resolution_note=note,
            must_surface=True,
        )
        existing = next((i for i, c in enumerate(conflicts) if c.conflict_id == conflict_id), None)
        if existing is None:
            conflicts.append(shortage)
        else:
            conflicts[existing] = shortage
    cards = [item.recipe for item in selected]
    metrics = GlobalMetrics(
        meat_veg=f"{sum(c.meat_veg == '荤' for c in cards)}:{sum(c.meat_veg == '素' for c in cards)}",
        cold_hot=f"{sum(c.temp == '冷' for c in cards)}:{sum(c.temp == '热' for c in cards)}",
        methods=sorted(methods),
        total_minutes=(
            sum(c.duration_min for c in cards)
            if all(c.duration_min is not None for c in cards)
            else None
        ),
    )
    return MealPlan(
        version=version,
        turn=constraints.meta.turn,
        slots=slots,
        global_metrics=metrics,
        conflicts=conflicts,
        total_score=sum(item.score for item in selected),
    )
