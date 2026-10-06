"""verify 测试的公共构造件：打桩卡片 / 硬约束 / 真实数据加载。"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

import pytest

from solver.schema import HardConstraints, Ingredient, RecipeCard
from verify.allergen_match import AllergenTables, load_tables
from verify.exist import DishIndex, build_index

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CARDS_PATH = PROJECT_ROOT / "data" / "processed" / "recipe_cards.json"


def make_card(
    dish_id: str = "t-0001",
    name: str = "测试菜",
    ingredients: tuple[tuple[str, str], ...] = (),
    raw_label: tuple[str, ...] = (),
    allergens: tuple[str, ...] = (),
    tendency: dict[str, int | None] | None = None,
    **fields,
) -> RecipeCard:
    """打桩卡片。ingredients 为 (name, normalized) 对；tendency 缺省全 null。"""
    return RecipeCard(
        dish_id=dish_id,
        name=name,
        ingredients=[Ingredient(name=n, normalized=z) for n, z in ingredients],
        raw_label=list(raw_label),
        allergens=list(allergens),
        nutrition_tendency=tendency
        or {dim: None for dim in ("钠", "糖", "嘌呤", "脂", "纤维", "蛋白")},
        **fields,
    )


def make_hard(**kwargs) -> HardConstraints:
    return HardConstraints(**kwargs)


@cache
def _real_cards() -> tuple[RecipeCard, ...]:
    raw = json.loads(CARDS_PATH.read_text(encoding="utf-8"))
    return tuple(RecipeCard.model_validate(item) for item in raw)


@pytest.fixture()
def real_cards() -> tuple[RecipeCard, ...]:
    return _real_cards()


@pytest.fixture()
def real_index(real_cards) -> DishIndex:
    return build_index(real_cards)


@pytest.fixture()
def real_tables() -> AllergenTables:
    return load_tables()
