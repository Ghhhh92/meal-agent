"""Dietary categories shared by constraint extraction and card filtering."""

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from solver.schema import RecipeCard


@dataclass(frozen=True)
class DietClass:
    phrases: tuple[str, ...]
    roots: tuple[str, ...]
    exempt: tuple[str, ...]


@cache
def load_diet_classes() -> dict[str, DietClass]:
    path = Path(__file__).resolve().parents[1] / "data/lexicons/diet_classes.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        tag: DietClass(
            tuple(entry["phrases"]),
            tuple(sorted(entry["roots"], key=len, reverse=True)),
            tuple(sorted(entry["exempt"], key=len, reverse=True)),
        )
        for tag, entry in data.items()
    }


def diet_violation(card: RecipeCard, diet: DietClass) -> str | None:
    for item in card.ingredients:
        for name in (item.name, item.normalized):
            remaining = name
            for plant_name in diet.exempt:
                # Keep a separator so removing a plant name cannot create a new match.
                remaining = remaining.replace(plant_name, " ")
            if root := next((root for root in diet.roots if root in remaining), None):
                return f"{name}（含「{root}」）"
    if card.meat_veg == "荤":
        return "菜谱标为荤"
    if card.meat_veg != "素" or not card.ingredients:
        return "缺少可确认的纯素食材记录"
    return None
