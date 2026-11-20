"""Ingredient-based estimates for a small, explicitly reviewed recipe subset."""

import json
import re
from functools import cache
from pathlib import Path

from solver.schema import NutritionMember, RecipeCard

METRICS = {
    "energy_kcal": ("能量", "千卡"),
    "protein_g": ("蛋白质", "克"),
    "fat_g": ("脂肪", "克"),
    "sugar_g": ("糖", "克"),
    "fiber_g": ("膳食纤维", "克"),
    "sodium_mg": ("钠", "毫克"),
}
_WEIGHT = re.compile(r"(\d+(?:\.\d+)?)\s*(克|g|千克|kg)", re.IGNORECASE)


@cache
def _references():
    path = Path(__file__).resolve().parents[1] / "data/lexicons/nutrition_sr_legacy.json"
    return json.loads(path.read_text(encoding="utf-8"))


def recipe_intake(card: RecipeCard | None) -> dict[str, float | None]:
    source = _references()
    mapping = source["recipes"].get(card.dish_id, {}) if card else {}
    result = dict.fromkeys(METRICS, None)
    if not mapping or not card or not card.ingredients:
        return result
    components = []
    for item in card.ingredients:
        match = _WEIGHT.fullmatch(item.amount_text or "")
        if not match or item.normalized not in mapping:
            return result
        grams = float(match[1]) * (1000 if match[2].lower() in ("kg", "千克") else 1)
        components.append((grams, source["foods"][mapping[item.normalized]]["per_100g"]))
    for metric in METRICS:
        if all(metric in values for _, values in components):
            result[metric] = sum(grams * values[metric] / 100 for grams, values in components)
    return result


def estimate_meal(cards, members: list[NutritionMember]):
    parts = [recipe_intake(card) for card in cards]
    total = {
        key: sum(part[key] for part in parts) if parts and all(part[key] is not None for part in parts) else None
        for key in METRICS
    }
    shares = sum(member.share for member in members)
    return [
        {key: None if value is None else value * member.share / shares for key, value in total.items()}
        for member in members
    ]


def intake_notes(cards, members: list[NutritionMember]) -> tuple[str, ...]:
    estimates = estimate_meal(cards, members)
    equal = len({member.share for member in members}) == 1
    basis = "各成员等分" if equal else "按填写的相对份量分摊"
    notes = [f"营养估算：每道按原菜谱一批的原料用量计算，{basis}。来源为 USDA FDC SR Legacy 参考食材；未计烹饪损耗。"]
    for member, values in zip(members, estimates, strict=True):
        details = []
        for key, (label, unit) in METRICS.items():
            value = values[key]
            details.append(f"{label}数据不足" if value is None else f"{label}约{value:.1f}{unit}")
        for key, target, is_max in (("sodium_mg", member.max_sodium_mg, True),
                                    ("protein_g", member.min_protein_g, False)):
            if target is not None:
                value = values[key]
                status = ("无法核对" if value is None else
                          "达到填写的目标" if (value <= target if is_max else value >= target) else
                          "未达到填写的目标")
                details.append(f"{METRICS[key][0]}目标{status}" if status == "无法核对" else f"{METRICS[key][0]}{status}")
        notes.append(f"营养估算 · {member.name}：{'；'.join(details)}。")
    return tuple(notes)
