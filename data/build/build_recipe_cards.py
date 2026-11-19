from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

from data.build.verify_dataset import (
    COLD_KEYWORDS,
    CONDIMENT_WHITELIST,
    MEAT_PATTERN,
    SEG_PREFIX,
    normalize_ingredient,
)
from solver.schema import Ingredient, RecipeCard
from verify.timing import analyze_steps, missing_main_steps

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CSV_PATH = PROJECT_ROOT / "data/raw/recipes_sample_2000.csv"
INGREDIENT_DICT_PATH = PROJECT_ROOT / "data/lexicons/ingredient_dict.json"
ALLERGEN_ALIAS_PATH = PROJECT_ROOT / "data/lexicons/allergen_alias.json"
OUTPUT_PATH = PROJECT_ROOT / "data/processed/recipe_cards.json"

METHOD_PATTERNS = {
    "蒸": r"蒸",
    "烤": r"烤",
    "熬煮": r"熬煮",
    "煮": r"煮",
    "炒": r"炒",
    "凉拌": r"凉拌|拌匀",
    "焯水": r"焯水|焯烫",
    "炖": r"炖",
    "焖": r"焖",
    "煎": r"煎",
    "炸": r"炸",
    "卤": r"卤",
    "煲": r"煲",
    "灼": r"灼",
    "烧": r"烧",
}

HOT_PATTERN = re.compile(r"蒸|煮|炖|炒|烤|焖|煎|炸|烧|煲|熬|卤|灼")
AMOUNT_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?)\s*"
    r"(小勺|大勺|汤匙|茶匙|毫升|ml|ML|克|g|G|kg|千克|斤|两|个|只|条|"
    r"根|片|块|颗|粒|把|勺|杯|碗|朵|瓣|张|段|大匙|小匙|寸)"
)

SOUP_KEYWORDS = ("汤", "羹", "粥")
STAPLE_KEYWORDS = ("饭", "面", "馒头", "包子", "包", "饺子", "饼", "粉", "馄饨", "馍")
DESSERT_KEYWORDS = (
    "蛋糕",
    "布丁",
    "饼干",
    "慕斯",
    "派",
    "挞",
    "曲奇",
    "甜品",
    "糖水",
    "冰淇淋",
    "雪糕",
    "果冻",
    "奶昔",
    "膏",
)
COLD_DISH_KEYWORDS = ("凉拌", "拌菜", "沙拉", "冷盘")

NUTRITION_KEYS = ("钠", "糖", "嘌呤", "脂", "纤维", "蛋白")


def _load_json(path: Path) -> dict[str, str]:
    return json.loads(path.read_text(encoding="utf-8"))


def _split_labels(text: str) -> list[str]:
    return [item.strip() for item in re.split(r"[、,，]", text or "") if item.strip()]


def _split_steps(text: str) -> list[str]:
    return [item.strip() for item in re.split(r"[；;]", text or "") if item.strip()]


def _parse_ingredients(
    text: str,
    ingredient_dict: dict[str, str],
) -> list[Ingredient]:
    ingredients: list[Ingredient] = []

    for raw_piece in re.split(r"[；;]", text or ""):
        piece = raw_piece.strip()
        if not piece:
            continue

        match = SEG_PREFIX.match(piece)
        segment = match.group(1) if match else None
        clean_piece = SEG_PREFIX.sub("", piece).strip()

        name = normalize_ingredient(clean_piece)
        if not name:
            continue

        normalized = ingredient_dict.get(name, name)
        amount_match = AMOUNT_PATTERN.search(clean_piece)

        amount = float(amount_match.group(1)) if amount_match else None
        amount_text = amount_match.group(0) if amount_match else None

        ingredients.append(
            Ingredient(
                segment=segment,
                name=name,
                normalized=normalized,
                amount=amount,
                amount_text=amount_text,
            )
        )

    return ingredients


def _extract_duration_min(steps: str) -> int | None:
    return analyze_steps(tuple(_split_steps(steps))).duration_min


def _infer_meat_veg(ingredient_text: str, ingredients: list[Ingredient]) -> str:
    if not ingredients:
        return "不确定"

    # 按已解析出的食材逐项判断，避免在整段文本上做裸子串匹配。
    # 这些是已知会命中 MEAT_PATTERN、但实际不是荤食材的名称。
    non_meat_names = {"川贝", "川贝粉", "贝贝南瓜"}

    for ingredient in ingredients:
        name = ingredient.normalized or ingredient.name

        if name in non_meat_names:
            continue

        if any(condiment in name for condiment in CONDIMENT_WHITELIST):
            continue

        if re.search(MEAT_PATTERN, name):
            return "荤"

    return "素"


def _infer_temp(steps: str) -> str:
    if any(keyword in steps for keyword in COLD_KEYWORDS):
        return "冷"
    if HOT_PATTERN.search(steps):
        return "热"
    return "不确定"


def _infer_methods(steps: str) -> list[str]:
    hits = [name for name, pattern in METHOD_PATTERNS.items() if re.search(pattern, steps or "")]

    if "熬煮" in hits and "煮" in hits:
        hits.remove("煮")

    return hits


def _infer_role(
    name: str,
    labels: list[str],
    steps: str,
    temp: str,
    methods: list[str],
) -> str:
    if any(keyword in name for keyword in DESSERT_KEYWORDS):
        return "甜点"

    if any(keyword in name for keyword in SOUP_KEYWORDS):
        return "汤羹"

    if any(keyword in name for keyword in STAPLE_KEYWORDS):
        return "主食"

    if any(keyword in name for keyword in COLD_DISH_KEYWORDS):
        return "凉菜"

    if temp == "冷" and re.search(r"凉拌|拌匀", steps or ""):
        return "凉菜"

    if "甜品" in labels:
        return "甜点"

    if temp == "热" or any(method != "凉拌" for method in methods):
        return "热菜"

    return "其他"


def _detect_allergens(
    ingredients: list[Ingredient],
    allergen_alias: dict[str, str],
) -> list[str]:
    allergens: list[str] = []

    for ingredient in ingredients:
        canonical = allergen_alias.get(ingredient.name) or allergen_alias.get(ingredient.normalized)
        if canonical and canonical not in allergens:
            allergens.append(canonical)

    return allergens


def build_recipe_cards() -> list[RecipeCard]:
    ingredient_dict = _load_json(INGREDIENT_DICT_PATH)
    allergen_alias = _load_json(ALLERGEN_ALIAS_PATH)
    cards: list[RecipeCard] = []

    with CSV_PATH.open("r", encoding="gbk", newline="") as file:
        reader = csv.DictReader(file)

        for index, row in enumerate(reader, start=1):
            name = (row.get("名称") or "").strip()
            ingredient_text = row.get("食材清单") or ""
            steps_text = row.get("烹饪步骤") or ""
            labels = _split_labels(row.get("label") or "")

            ingredients = _parse_ingredients(ingredient_text, ingredient_dict)
            methods = _infer_methods(steps_text)
            temp = _infer_temp(steps_text)

            cards.append(
                RecipeCard(
                    dish_id=f"r{index:04d}",
                    name=name,
                    ingredients=ingredients,
                    steps=_split_steps(steps_text),
                    duration_min=None if missing_main_steps(tuple(_split_steps(steps_text)), ingredients)
                    else _extract_duration_min(steps_text),
                    raw_label=labels,
                    meat_veg=_infer_meat_veg(ingredient_text, ingredients),
                    temp=temp,
                    cook_method=methods,
                    role=_infer_role(name, labels, steps_text, temp, methods),
                    allergens=_detect_allergens(ingredients, allergen_alias),
                    nutrition_tendency={key: None for key in NUTRITION_KEYS},
                )
            )

    return cards


def main() -> None:
    parser = argparse.ArgumentParser(description="构建或更新派生菜谱卡片")
    parser.add_argument("--refresh-timing", action="store_true", help="只从现有步骤刷新时长")
    args = parser.parse_args()
    if args.refresh_timing:
        records = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        for record in records:
            steps = tuple(record["steps"])
            ingredients = [Ingredient.model_validate(item) for item in record["ingredients"]]
            record["duration_min"] = (
                None if missing_main_steps(steps, ingredients) else analyze_steps(steps).duration_min
            )
    else:
        records = [card.model_dump(mode="json") for card in build_recipe_cards()]
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(
            records,
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    role_counts: dict[str, int] = {}
    for record in records:
        role_counts[record["role"]] = role_counts.get(record["role"], 0) + 1

    print(f"✓ RecipeCard: {len(records)}")
    print(f"✓ 写入: {OUTPUT_PATH.relative_to(PROJECT_ROOT)}")
    print(f"✓ role 分布: {role_counts}")

    if records:
        first = records[0]
        print(
            "✓ first:",
            first["dish_id"],
            first["name"],
            first["duration_min"],
            first["role"],
            first["cook_method"],
        )


if __name__ == "__main__":
    main()
