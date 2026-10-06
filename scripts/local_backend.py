"""【临时，B/E 交付后删除】本地联调用的候选菜后端，只供 scripts/ 下的测试脚本使用。

B 的检索（retrieval/）和 E 的硬约束过滤（verify/）还没交付，api/pipeline 的 BACKEND 为 None，
真实链路接不上。这里用 data/raw/recipes_sample_2000.csv 拼一份最简单的 turn.Backend，
让 dialog/ 和 api/ 的多轮逻辑先能端到端跑起来。

禁止接进 api/pipeline 或任何正式代码：dialog/turn.py 规定过敏原过滤只能有一份实现（归 E，
D1 任务卡 E1），这里的过滤是第二份，只为测试而存在。用法：

    from scripts.local_backend import build_backend
    pipeline.BACKEND = build_backend()

和 B 的正式卡片（contracts/recipe_card.md）相比的已知差距：

    role / meat_veg / temp / cook_method / nutrition_tendency  全部是默认值（其他 / 不确定 / 空）。
        「几菜几汤」、荤素冷热搭配、按角色换菜都测不准，结果只能说明 dialog 的流程，不说明搭配质量。
    duration_min  把步骤里所有「N 分钟 / N 小时」加起来的粗估，没写时长的为 None。
    allergens     配料名按 data/lexicons/allergen_alias.json 子串匹配，再按 allergen_expansion 上位展开。
    检索排序      没有语义检索：标签命中餐次、功效、菜系的排前面，其余按 CSV 行序。

硬约束过滤（同样是临时实现）：

    hard.allergens            卡片 allergens 有交集，或任一配料名包含该过敏原，剔除
    hard.forbidden_ingredients 任一配料名包含该词，剔除
    hard.forbidden_tags       spicy：标签带「辣」或配料含辣椒类；alcohol：配料含酒；raw 不处理
"""

import csv
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from dialog import turn
from dialog.constraint import expand_allergens, load_data
from solver.schema import ConstraintStack, Ingredient, PlanSlot, RecipeCard

ROOT = Path(__file__).resolve().parent.parent
RECIPES_CSV = ROOT / "data" / "raw" / "recipes_sample_2000.csv"

_SEGMENT = re.compile(r"^([A-Za-z一-鿿]{1,4}料)[：:]")
_AMOUNT = re.compile(r"(\d+(?:\.\d+)?)")
_MINUTES = re.compile(r"(\d+(?:\.\d+)?)\s*(分钟|小时)")
_SPICY_INGREDIENTS = (
    "辣椒",
    "花椒",
    "剁椒",
    "辣酱",
    "豆瓣",
    "麻椒",
    "小米椒",
    "泡椒",
    "朝天椒",
    "辣油",
)
_ALCOHOL_INGREDIENTS = ("酒",)


@dataclass(frozen=True)
class LocalLibrary:
    cards: tuple[RecipeCard, ...]
    by_id: dict[str, RecipeCard]

    def lookup(self, recipe_id: str) -> RecipeCard | None:
        return self.by_id.get(recipe_id)


def build_backend(path: Path = RECIPES_CSV) -> turn.Backend:
    lib = load_library(path)

    def pool(stack: ConstraintStack) -> Sequence[RecipeCard]:
        kept = [c for c in lib.cards if passes(c, stack)]
        return sorted(kept, key=lambda c: -_relevance(c, stack))

    def slot_check(slot: PlanSlot, stack: ConstraintStack) -> bool:
        card = lib.lookup(slot.recipe_id)
        return card is not None and passes(card, stack)

    return turn.Backend(pool=pool, slot_check=slot_check, recipes=lib.lookup)


@cache
def load_library(path: Path = RECIPES_CSV) -> LocalLibrary:
    with path.open(encoding="gbk", newline="") as f:
        rows = list(csv.DictReader(f))
    alias = load_data().allergen_alias
    # 长的别名先匹配，「虾皮」不会只命中「虾」以外的东西，但多命中无妨：结果是集合。
    alias_keys = sorted(alias, key=len, reverse=True)
    cards = tuple(_card(i, row, alias, alias_keys) for i, row in enumerate(rows, start=1))
    return LocalLibrary(cards=cards, by_id={c.dish_id: c for c in cards})


def passes(card: RecipeCard, stack: ConstraintStack) -> bool:
    """临时硬约束过滤。见模块说明，正式实现归 E。"""
    hard = stack.hard
    names = [i.name for i in card.ingredients] + [i.normalized for i in card.ingredients]
    if hard.allergens:
        if set(card.allergens) & set(hard.allergens):
            return False
        if any(a in n for a in hard.allergens for n in names):
            return False
    if any(f in n for f in hard.forbidden_ingredients for n in names):
        return False
    tags = set(hard.forbidden_tags)
    if "spicy" in tags and _is_spicy(card, names):
        return False
    return not ("alcohol" in tags and any(a in n for a in _ALCOHOL_INGREDIENTS for n in names))


def _is_spicy(card: RecipeCard, names: list[str]) -> bool:
    if any("辣" in label and "不辣" not in label for label in card.raw_label):
        return True
    return any(s in n for s in _SPICY_INGREDIENTS for n in names)


def _relevance(card: RecipeCard, stack: ConstraintStack) -> int:
    labels = card.raw_label
    score = 0
    slot = stack.structure.meal_slot
    if slot != "未指定" and slot in labels:
        score += 3
    score += sum(1 for e in stack.soft.efficacy if any(e in label for label in labels))
    score += sum(
        1
        for c, w in stack.soft.cuisine_pref.items()
        if w > 0 and any(c in label for label in labels)
    )
    return score


def _card(
    index: int, row: dict[str, str], alias: dict[str, str], alias_keys: list[str]
) -> RecipeCard:
    ingredients = _ingredients(row.get("食材清单") or "")
    steps = [s.strip() for s in (row.get("烹饪步骤") or "").split("；") if s.strip()]
    labels = [s.strip() for s in (row.get("label") or "").split("、") if s.strip()]
    found = {alias[k] for i in ingredients for k in alias_keys if k in i.name}
    return RecipeCard(
        dish_id=f"r{index:04d}",
        name=(row.get("名称") or "").strip(),
        ingredients=ingredients,
        steps=steps,
        duration_min=_duration(steps),
        raw_label=labels,
        allergens=expand_allergens(sorted(found)) if found else [],
    )


def _ingredients(text: str) -> list[Ingredient]:
    out: list[Ingredient] = []
    for piece in text.split("；"):
        piece = piece.strip()
        if not piece:
            continue
        segment = None
        if m := _SEGMENT.match(piece):
            segment = m.group(1)
            piece = piece[m.end() :]
        piece = re.sub(r"（.*?）|\(.*?\)", "", piece).strip()
        m = _AMOUNT.search(piece)
        name = piece[: m.start()].strip() if m else piece
        name = name or piece
        amount_text = piece[m.start() :].strip() if m else None
        out.append(
            Ingredient(
                segment=segment,
                name=name,
                normalized=name,
                amount=float(m.group(1)) if m else None,
                amount_text=amount_text or None,
            )
        )
    return out


def _duration(steps: list[str]) -> int | None:
    total = 0.0
    for step in steps:
        for value, unit in _MINUTES.findall(step):
            total += float(value) * (60 if unit == "小时" else 1)
    return round(total) if total > 0 else None
