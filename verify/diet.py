"""Dietary categories shared by constraint extraction and card filtering."""

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from solver.schema import RecipeCard


@dataclass(frozen=True)
class DietClass:
    phrases: tuple[str, ...]
    ingredients: frozenset[str]


@cache
def load_diet_classes() -> dict[str, DietClass]:
    path = Path(__file__).resolve().parents[1] / "data/lexicons/diet_classes.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        tag: DietClass(tuple(entry["phrases"]), frozenset(entry["ingredients"]))
        for tag, entry in data.items()
    }


def diet_violation(card: RecipeCard, diet: DietClass) -> str | None:
    names = {name for i in card.ingredients for name in (i.name, i.normalized)}
    if evidence := sorted(names & diet.ingredients):
        return "、".join(evidence)
    if card.meat_veg == "荤":
        return "菜谱标为荤"
    if card.meat_veg != "素" or not card.ingredients:
        return "缺少可确认的纯素食材记录"
    return None
