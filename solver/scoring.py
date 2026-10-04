"""Deterministic scoring of candidates already filtered by verify/."""

from __future__ import annotations

from collections.abc import Sequence

from solver.schema import ConstraintStack, RecipeCard, ScoredRecipe

# Match D's label vocabulary; these are soft scoring signals, not safety rules.
# Each entry is (positive labels, explicit negative labels, nutrition dimension).
TASTE_EVIDENCE: dict[str, tuple[tuple[str, ...], tuple[str, ...], str | None]] = {
    "spicy": (("辣", "椒麻"), ("不辣", "无辣", "非辣"), None),
    "sweet": (("甜", "蜜汁"), ("不甜", "无糖", "低糖", "少糖"), "糖"),
    "sodium": (("咸", "椒盐"), ("不咸", "无盐", "低盐", "少盐", "低钠"), "钠"),
    "sour": (("酸",), ("不酸", "无酸"), None),
    "oil": (("油腻", "口味较重", "浓郁"), ("不油腻", "无油", "低油", "少油", "低脂"), "脂"),
    "umami": (("鲜", "鲜美", "鲜香"), ("不鲜", "无鲜味"), None),
    "light": (
        ("清淡", "清爽", "爽口"),
        ("不清淡", "油腻", "口味较重", "浓郁", "麻辣", "香辣"),
        None,
    ),
}
DUPLICATE_NAME_PENALTY = -20.0


def _taste_signal(card: RecipeCard, dimension: str) -> int:
    positive, negative, nutrition = TASTE_EVIDENCE[dimension]
    if any(term in label for term in negative for label in card.raw_label):
        return -1
    # High fat contradicts lightness just as in dialog/patch.
    nutrient = "脂" if dimension == "light" else nutrition
    tendency = card.nutrition_tendency.get(nutrient) if nutrient else None
    if dimension == "light" and tendency is not None and tendency >= 1:
        return -1
    if any(term in label for term in positive for label in card.raw_label):
        return 1
    if tendency is not None and abs(tendency) >= 1:
        return (1 if tendency < 0 else -1) if dimension == "light" else (1 if tendency > 0 else -1)
    return 0


def _ratio_score(target: str, value: str, categories: tuple[str, str]) -> float:
    if value not in categories:
        return 0.0
    try:
        a, b = (int(part) for part in target.split(":"))
    except (TypeError, ValueError):
        return 0.0
    if a < 0 or b < 0 or a + b == 0:
        return 0.0
    share = (a if value == categories[0] else b) / (a + b)
    return 4.0 * (2.0 * share - 1.0)


def _components(card: RecipeCard, constraints: ConstraintStack) -> dict[str, float]:
    components = {
        f"taste.{dim}": 10.0 * constraints.soft.taste.get(dim, 0.0) * _taste_signal(card, dim)
        for dim in TASTE_EVIDENCE
    }
    structure = constraints.structure
    components["meat_veg"] = _ratio_score(
        structure.meat_veg_ratio.target, card.meat_veg, ("荤", "素")
    )
    components["temperature"] = _ratio_score(
        structure.cold_hot_ratio.target, card.temp, ("冷", "热")
    )
    minimum = structure.method_diversity.min_distinct
    components["method_diversity"] = 2.0 * min(len(set(card.cook_method)), minimum) / minimum
    budget = constraints.time_budget
    limit = budget.per_dish_max_minutes or budget.max_minutes
    components["time"] = (
        0.0
        if limit is None
        else (
            -2.0
            if card.duration_min is None
            else 4.0 * max(-1.0, min(1.0, 1.0 - card.duration_min / limit))
        )
    )
    components["duplicate_name"] = 0.0
    return components


def score_candidates(
    candidates: Sequence[RecipeCard],
    constraints: ConstraintStack,
) -> list[ScoredRecipe]:
    """Return descending scores, preserving retrieval order on ties.

    Missing taste evidence is neutral. Same-name duplicates receive a penalty
    except the best base-score representative. Inputs are never mutated;
    callers must enforce hard constraints before passing candidates here.
    """
    components = [_components(card, constraints) for card in candidates]
    best: dict[str, int] = {}
    for index, card in enumerate(candidates):
        previous = best.get(card.name)
        if previous is None or sum(components[index].values()) > sum(components[previous].values()):
            best[card.name] = index
    scored: list[ScoredRecipe] = []
    for index, card in enumerate(candidates):
        parts = components[index]
        if best[card.name] != index:
            parts["duplicate_name"] = DUPLICATE_NAME_PENALTY
        scored.append(
            ScoredRecipe(
                recipe=card,
                score=sum(parts.values()),
                component_scores=parts,
                reason_codes=[f"match:{key}" for key, value in parts.items() if value > 0],
                penalty_codes=[f"penalty:{key}" for key, value in parts.items() if value < 0],
            )
        )
    return sorted(scored, key=lambda item: item.score, reverse=True)
