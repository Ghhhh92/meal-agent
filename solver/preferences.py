"""Shared label evidence for retrieval and solver preferences."""

import json
from functools import cache
from pathlib import Path

from solver.schema import ConstraintStack, RecipeCard


@cache
def _efficacy_labels() -> dict[str, list[str]]:
    path = Path(__file__).resolve().parents[1] / "data/lexicons/efficacy_labels.json"
    return json.loads(path.read_text(encoding="utf-8"))["labels"]


def preference_components(card: RecipeCard, stack: ConstraintStack) -> dict[str, float]:
    labels = set(card.raw_label)
    efficacy = _efficacy_labels()
    parts = {
        "meal_slot": 2.5
        * (stack.structure.meal_slot != "未指定" and stack.structure.meal_slot in labels),
        "efficacy": 2.0
        * sum(
            bool(labels.intersection(efficacy.get(term, [term])))
            for term in set(stack.soft.efficacy)
        ),
        "cuisine": sum(
            3.0 * weight for term, weight in stack.soft.cuisine_pref.items() if term in labels
        ),
    }
    # Texture needs explicit label/step evidence; a cooking method alone is insufficient.
    text = " ".join([*card.raw_label, *card.steps])
    aliases = {
        "软烂": ("软烂", "酥烂", "软糯", "煮烂", "炖烂", "炖至软", "入口即化"),
        "清淡易消化": ("易消化", "容易消化", "健胃消食"),
    }
    parts["texture"] = 2.0 * sum(
        any(term in text for term in aliases.get(texture, (texture,)))
        for texture in set(stack.soft.texture)
    )
    return parts
