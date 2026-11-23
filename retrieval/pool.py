from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from solver.preferences import preference_components
from solver.schema import ConstraintStack, RecipeCard

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CARDS_PATH = PROJECT_ROOT / "data/processed/recipe_cards.json"


@lru_cache(maxsize=4)
def load_cards(path: Path | None = None) -> tuple[RecipeCard, ...]:
    """加载 B 生成的 RecipeCard；文件不存在或为空时返回空池。"""
    path = path if path is not None else CARDS_PATH
    if not path.exists():
        return ()

    raw = json.loads(path.read_text(encoding="utf-8"))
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

    score += sum(preference_components(card, stack).values())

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
    cards = [
        card.model_copy(update={"retrieval_score": _score(card, stack)}) for card in load_cards()
    ]
    if not cards:
        return []

    return sorted(
        cards,
        key=lambda card: (-card.retrieval_score, _role_rank(card), card.dish_id),
    )


# ── 同分次序：正餐优先 ──────────────────────────────────────────────────
#
# 为什么需要这一步：_score 只在「用户明确说到的条件」上加减分，没有基础分。
# 所以约束信号一弱（例如「今晚吃啥比较好？」「帮我想顿晚饭」），2000 道菜会**同分**，
# 排序退化成按 dish_id 升序 = 菜谱 CSV 的原始行序 —— 实测第 1 行是「秋梨膏」
# （膏方甜点），于是「今晚吃啥」的第一道菜就是它；「请客一桌」更是直接返回前 6 行，
# 里面塞了 3 个甜品/饮品。
#
# 因此把「菜品角色」作为**同分时的次序键**（不动 retrieval_score 的值）：
# 正餐角色排在「其他（角色未判定）」和「甜点/点心」之前。这只是同分时的次序，
# 有实分差时完全不影响原有排序；用户点名要甜点时，role_plan 的角色配额
# 仍会照常加分把它们抬上来，不会被永久压住。
_MAIN_ROLES = frozenset({"热菜", "凉菜", "汤羹", "主食"})

# 「下午茶 + 甜」同时出现 = 点心/饮品（实测 422 张：马卡龙、泡芙、奶茶、雪媚娘、
# 绿豆汤、银耳羹…），不该占正餐主位。
# ⚠️ 这不表示它们的角色判对了：角色是从菜名后缀推的，这批里有 165 张被判成「热菜」、
# 65 张判成「主食」（雪媚娘 / 豆沙馅 / 苏式绿豆汤 都在里面），所以光靠 role 挡不住。
# 真正的修法是把角色判定改成「先看 下午茶+甜 → 甜点/饮品」，那属于数据层（B）。
# 这里只在同分次序上把它们压到正餐之后，不改判定、不改分数。
_SIDE_LABEL = "下午茶"
_SWEET_LABEL = "甜"


def _role_rank(card: RecipeCard) -> int:
    """同分次序：正餐 0 < 其他/未判定 1 < 甜点/点心 2。"""
    labels = card.raw_label or ()
    if card.role == "甜点" or (_SIDE_LABEL in labels and _SWEET_LABEL in labels):
        return 2
    if card.role in _MAIN_ROLES:
        return 0
    return 1


# 契约兼容别名
pool = candidates
