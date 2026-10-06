"""Role quotas, defaults and shortage acceptance cases."""

from collections import Counter

import pytest

from solver.compose import compose_plan
from solver.schema import Conflict, RecipeCard, ScoredRecipe
from solver.tests.test_contract import constraint_stack


def candidate(index, role="热菜", score=0, name=None, **fields):
    return ScoredRecipe(
        recipe=RecipeCard(dish_id=str(index), name=name or f"菜{index}", role=role, **fields),
        score=score,
    )


@pytest.mark.parametrize(
    ("people", "count"), [(1, 3), (2, 3), (3, 3), (4, 4), (5, 5), (6, 6), (20, 6)]
)
def test_people_defaults(people, count):
    pool = [candidate(i, role=["凉菜", "热菜", "汤羹"][i % 3]) for i in range(10)]
    plan = compose_plan(pool, constraint_stack(people=people))
    print(f"people={people} slots={len(plan.slots)} roles={[s.role for s in plan.slots]}")
    assert len(plan.slots) == count
    assert all(slot.servings == people for slot in plan.slots)


def test_role_plan_takes_precedence_and_preserves_quota_order():
    quotas = {"凉菜": 1, "热菜": 2, "汤羹": 1}
    pool = [
        candidate(1, "汤羹", 50),
        candidate(2, "其他", 99),
        candidate(3, "热菜", 30),
        candidate(4, "凉菜", 10),
        candidate(5, "热菜", 20),
    ]
    stack = constraint_stack(people=6, dish_count=9, role_plan=quotas)
    before = stack.model_dump(), [c.model_dump() for c in pool]
    plan = compose_plan(pool, stack, version=3)
    assert [s.role for s in plan.slots] == ["凉菜", "热菜", "热菜", "汤羹"]
    assert Counter(s.role for s in plan.slots) == quotas
    assert [s.slot_id for s in plan.slots] == ["slot-1", "slot-2", "slot-3", "slot-4"]
    assert plan.version == 3 and plan.total_score == 110
    assert (stack.model_dump(), [c.model_dump() for c in pool]) == before


def test_explicit_dish_count_overrides_people_default():
    plan = compose_plan([candidate(i) for i in range(8)], constraint_stack(people=6, dish_count=1))
    assert len(plan.slots) == 1


def test_shortage_is_surfaced_without_cross_role_substitution():
    stack = constraint_stack(role_plan={"凉菜": 1, "热菜": 2, "汤羹": 1})
    pool = [candidate(1, "热菜"), candidate(2, "热菜"), candidate(3, "其他", 100)]
    plan = compose_plan(pool, stack)
    assert [s.role for s in plan.slots] == ["热菜", "热菜"]
    assert [s.slot_id for s in plan.slots] == ["slot-1", "slot-2"]
    conflict = plan.conflicts[0]
    assert conflict.kind == "resource" and conflict.must_surface
    assert "凉菜1道" in conflict.resolution_note and "汤羹1道" in conflict.resolution_note
    assert compose_plan(pool, stack).model_dump() == plan.model_dump()
    print(conflict.resolution_note)


def test_same_name_and_same_id_are_never_repeated():
    pool = [
        candidate(1, score=10, name="相同"),
        candidate(2, score=9, name="相同"),
        candidate(1, score=8, name="另一个名字"),
        candidate(3, score=7, name="其它"),
    ]
    plan = compose_plan(pool, constraint_stack())
    assert [s.recipe_id for s in plan.slots] == ["1", "3"]
    assert "菜品1道" in plan.conflicts[0].resolution_note


def test_only_same_name_pool_returns_partial_plan():
    plan = compose_plan([candidate(i, name="重名") for i in range(4)], constraint_stack())
    assert len(plan.slots) == 1
    assert "菜品2道" in plan.conflicts[0].resolution_note


def test_empty_pool_is_safe_with_zero_score():
    plan = compose_plan([], constraint_stack(role_plan={"热菜": 3}))
    assert plan.slots == [] and plan.total_score == 0
    assert plan.conflicts == []
    assert plan.global_metrics.total_minutes == 0


def test_equal_scores_preserve_input_order_regardless_of_method_count():
    pool = [
        candidate(1, cook_method=["蒸"]),
        candidate(2, cook_method=["蒸"]),
        candidate(3, cook_method=["炒", "炖", "炸", "烤", "煮", "蒸", "拌"]),
        candidate(4, cook_method=["炖"]),
    ]
    plan = compose_plan(pool, constraint_stack(dish_count=3))
    assert [s.recipe_id for s in plan.slots] == ["1", "2", "3"]
    # Method diversity never overrides a higher scored candidate.
    pool[1].score = 1
    assert compose_plan(pool, constraint_stack(dish_count=2)).slots[0].recipe_id == "2"


def test_table_ratios_replace_all_meat_all_hot_with_balanced_plan():
    pool = [candidate(i, score=10, meat_veg="荤", temp="热") for i in range(5)]
    pool.extend(
        [
            candidate(5, score=9, meat_veg="素", temp="冷"),
            candidate(6, score=8, meat_veg="素", temp="热"),
        ]
    )
    plan = compose_plan(pool, constraint_stack(dish_count=5))
    assert plan.global_metrics.meat_veg == "3:2"
    assert plan.global_metrics.cold_hot == "1:4"
    assert plan.total_score == 47


def test_balancing_keeps_role_quotas_and_deduplicates():
    stack = constraint_stack(role_plan={"凉菜": 1, "热菜": 2})
    stack.structure.meat_veg_ratio.target = "1:2"
    pool = [
        candidate(1, "凉菜", score=10, meat_veg="荤", temp="冷"),
        candidate(2, score=10, meat_veg="荤", temp="热"),
        candidate(3, score=10, meat_veg="荤", temp="热"),
        candidate(4, "凉菜", score=9, meat_veg="素", temp="冷"),
        candidate(5, score=9, meat_veg="素", temp="热"),
        candidate(6, score=9, meat_veg="素", temp="热", name="菜5"),
    ]
    before = [item.model_dump() for item in pool], stack.model_dump()
    plan = compose_plan(pool, stack)
    assert Counter(slot.role for slot in plan.slots) == stack.structure.role_plan
    assert plan.global_metrics.meat_veg == "1:2"
    assert len({slot.dish_name for slot in plan.slots}) == 3
    assert ([item.model_dump() for item in pool], stack.model_dump()) == before


def test_unavailable_ratio_returns_existing_dishes_and_invalid_ratio_is_ignored():
    pool = [candidate(i, meat_veg="荤", temp="热") for i in range(3)]
    stack = constraint_stack(dish_count=3)
    stack.structure.meat_veg_ratio.target = "0:1"
    assert len(compose_plan(pool, stack).slots) == 3
    stack.structure.meat_veg_ratio.target = "bad"
    stack.structure.cold_hot_ratio.target = "0:0"
    assert [slot.recipe_id for slot in compose_plan(pool, stack).slots] == ["0", "1", "2"]


def test_coupled_ratios_can_replace_two_roles_together():
    stack = constraint_stack(role_plan={"主食": 1, "热菜": 1})
    stack.structure.meat_veg_ratio.target = "1:1"
    stack.structure.cold_hot_ratio.target = "1:1"
    pool = [
        candidate(1, "主食", score=10, meat_veg="荤", temp="热"),
        candidate(2, score=10, meat_veg="荤", temp="冷"),
        candidate(3, "主食", score=9, meat_veg="素", temp="冷"),
        candidate(4, score=9, meat_veg="荤", temp="热"),
    ]
    plan = compose_plan(pool, stack)
    assert plan.global_metrics.meat_veg == "1:1"
    assert plan.global_metrics.cold_hot == "1:1"
    assert [slot.recipe_id for slot in plan.slots] == ["3", "4"]


def test_metrics_known_and_unknown_durations():
    pool = [
        candidate(1, meat_veg="荤", temp="热", cook_method=["蒸"], duration_min=10),
        candidate(2, "凉菜", meat_veg="素", temp="冷", cook_method=["拌"], duration_min=5),
    ]
    plan = compose_plan(pool, constraint_stack(dish_count=2))
    assert plan.global_metrics.model_dump() == {
        "meat_veg": "1:1",
        "cold_hot": "1:1",
        "methods": ["拌", "蒸"],
        "total_minutes": 15,
    }
    pool[1].recipe.duration_min = None
    assert compose_plan(pool, constraint_stack(dish_count=2)).global_metrics.total_minutes is None


def test_existing_conflicts_preserved_and_shortage_id_not_duplicated():
    stack = constraint_stack(dish_count=2)
    old = Conflict(
        conflict_id="old",
        kind="soft_soft",
        parties=["a", "b"],
        detected_at_turn=1,
        resolution="explained",
        resolution_note="原有说明",
    )
    stack.conflicts = [old]
    pool = [candidate(1)]
    plan = compose_plan(pool, stack)
    assert plan.conflicts[0] == old
    assert len(plan.conflicts) == 2
    stack.conflicts = plan.conflicts
    assert len(compose_plan(pool, stack).conflicts) == 2
