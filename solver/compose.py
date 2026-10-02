"""Meal-plan composition boundary for the pure-function solver."""

from __future__ import annotations

from collections.abc import Sequence

from solver.schema import ConstraintStack, MealPlan, PlanSlot, ScoredRecipe

DEFAULT_DISH_COUNT = 3


def compose_plan(
    candidates: Sequence[ScoredRecipe],
    constraints: ConstraintStack,
    *,
    version: int = 1,
) -> MealPlan:
    """Compose scored candidates into a serializable meal plan.

    The contract-first baseline takes the leading candidates only.  It exists
    so API and verifier work can integrate before the optimization policy is
    ready; it does not replace hard filtering or final composition logic.
    """

    requested = constraints.structure.dish_count
    limit = requested if requested is not None else min(DEFAULT_DISH_COUNT, len(candidates))
    selected = list(candidates[:limit])
    slots = [
        PlanSlot(
            slot_id=f"slot-{index}",
            role=item.recipe.role,
            dish_name=item.recipe.name,
            recipe_id=item.recipe.dish_id,
            source="library",
            content_hash=item.recipe.dish_id,
            servings=constraints.structure.people,
            reason_codes=list(item.reason_codes),
        )
        for index, item in enumerate(selected, start=1)
    ]
    return MealPlan(
        version=version,
        turn=constraints.meta.turn,
        slots=slots,
        conflicts=list(constraints.conflicts),
        total_score=sum(item.score for item in selected),
    )
