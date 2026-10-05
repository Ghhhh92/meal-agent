from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from solver.schema import ConstraintStack, RecipeCard

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CARDS_PATH = PROJECT_ROOT / "data/processed/recipe_cards.json"


@lru_cache(maxsize=1)
def _load_cards() -> tuple[RecipeCard, ...]:
    """加载 B 生成的 RecipeCard；文件不存在或为空时返回空池。"""
    if not CARDS_PATH.exists():
        return ()

    raw = json.loads(CARDS_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return ()

    return tuple(RecipeCard.model_validate(item) for item in raw)


def _card_text(card: RecipeCard) -> str:
    parts = [
        card.name,
        *card.raw_label,
        card.meat_veg,
        card.temp,
        *card.cook_method,
        card.role,
        *(ingredient.normalized for ingredient in card.ingredients),
    ]
    return " ".join(part for part in parts if part)


def _score(card: RecipeCard, stack: ConstraintStack) -> float:
    """只做召回排序，不做任何 hard constraint 过滤。"""
    text = _card_text(card)
    score = 0.0

    normalized_ingredients = {i.normalized for i in card.ingredients}
    for ingredient in stack.inventory.must_use:
        if ingredient in normalized_ingredients or ingredient in text:
            score += 8.0

    for protein in stack.shared.main_protein_hint:
        if protein in text:
            score += 5.0

    for term, weight in stack.soft.taste.items():
        if term in text:
            score += 3.0 * weight

    for term, weight in stack.soft.cuisine_pref.items():
        if term in text:
            score += 3.0 * weight

    for term in stack.soft.efficacy:
        if term in text:
            score += 2.0

    for term in stack.soft.texture:
        if term in text:
            score += 2.0

    meal_slot = stack.structure.meal_slot
    if meal_slot != "未指定" and meal_slot in card.raw_label:
        score += 2.5

    if stack.structure.role_plan.get(card.role, 0) > 0:
        score += 1.5

    available_hits = sum(
        1
        for ingredient in stack.inventory.available
        if ingredient in normalized_ingredients or ingredient in text
    )
    score += min(available_hits, 5) * 0.25

    limit = stack.time_budget.per_dish_max_minutes or stack.time_budget.max_minutes
    if limit is not None and card.duration_min is not None and card.duration_min > limit:
        score -= 2.0

    return score


def candidates(stack: ConstraintStack) -> list[RecipeCard]:
    """返回按相关度排序的候选卡片流；空池时返回 []。"""
    cards = list(_load_cards())
    if not cards:
        return []

    return sorted(
        cards,
        key=lambda card: (-_score(card, stack), card.dish_id),
    )

# 契约兼容别名
pool = candidates
