"""Single-pass, role-aware composition from already-filtered candidates."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from solver.schema import Conflict, ConstraintStack, GlobalMetrics, MealPlan, PlanSlot, ScoredRecipe

DEFAULT_DISH_COUNT = 3


def compose_plan(
    candidates: Sequence[ScoredRecipe],
    constraints: ConstraintStack,
    *,
    version: int = 1,
) -> MealPlan:
    """Fill exact role quotas or a dish count without mutating the input stack.

    Same-name dishes cannot occur twice. Score ties prefer new cooking methods,
    then retrieval order. Shortages produce resource conflicts, not substitutions
    across roles. No safety filtering or iterative optimization happens here.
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
    selected: list[ScoredRecipe] = []
    names: set[str] = set()
    ids: set[str] = set()
    methods: set[str] = set()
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
        chosen = max(eligible, key=lambda c: (c.score, len(set(c.recipe.cook_method) - methods)))
        selected.append(chosen)
        names.add(chosen.recipe.name)
        ids.add(chosen.recipe.dish_id)
        methods.update(chosen.recipe.cook_method)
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
