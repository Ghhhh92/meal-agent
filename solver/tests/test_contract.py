"""Executable examples for the solver's public contract."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from solver.compose import compose_plan
from solver.schema import ConstraintStack, RecipeCard, SessionMeta
from solver.scoring import score_candidates


def constraint_stack(**structure: object) -> ConstraintStack:
    now = "2026-09-29T12:00:00+08:00"
    return ConstraintStack(
        meta=SessionMeta(
            session_id="session-example",
            trace_id="trace-example",
            source_mode="explicit",
            created_at=now,
            updated_at=now,
        ),
        structure=structure,
    )


def recipe(dish_id: str, name: str) -> RecipeCard:
    return RecipeCard(dish_id=dish_id, name=name)


def test_contract_first_pipeline_is_executable_and_deterministic() -> None:
    constraints = constraint_stack(people=2, dish_count=2)
    candidates = [recipe("r0001", "清蒸鱼"), recipe("r0002", "炒青菜")]

    scored = score_candidates(candidates, constraints)
    plan = compose_plan(scored, constraints, version=3)

    assert [slot.recipe_id for slot in plan.slots] == ["r0001", "r0002"]
    assert all(slot.servings == 2 for slot in plan.slots)
    assert plan.version == 3
    assert plan.total_score == 0.0


def test_schema_rejects_out_of_range_preferences() -> None:
    with pytest.raises(ValidationError):
        ConstraintStack.model_validate(
            {
                **constraint_stack().model_dump(),
                "soft": {"taste": {"spicy": 1.5}},
            }
        )


def test_schema_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        RecipeCard(dish_id="r0001", name="清蒸鱼", unexpected=True)


def test_hot_dish_role_round_trips() -> None:
    card = RecipeCard(dish_id="hot", name="清蒸鱼", role="热菜")
    assert RecipeCard.model_validate_json(card.model_dump_json()) == card


def test_unknown_recipe_role_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecipeCard(dish_id="hot", name="清蒸鱼", role="热盘")
