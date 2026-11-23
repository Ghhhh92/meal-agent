"""Let the model write a short pairing note, then keep it only if it sticks to the plan.

The model receives the dishes in the current plan with their role, cooking method,
temperature, meat or vegetable label and main ingredients, plus soft preferences the
user stated. It never receives the user's words, allergies or health data.

The rule menu has already been sent when this runs, so a rejected note costs nothing
but the note itself. A note is rejected when it:

* mentions no dish of the plan, or names a library dish that is not in the plan;
* mentions an ingredient that no dish in the plan contains;
* states numbers, nutrient amounts, health effects or allergies, which the menu
  facts cannot back.
"""

import json
import logging
import re
from collections.abc import Callable, Sequence
from functools import cache

from dialog.constraint.lexicon import load_data
from gen.adapters.chat_completions import ChatCompletions
from gen.understanding import ingredient_terms
from solver.schema import PlanVersion, RecipeCard

log = logging.getLogger(__name__)

MAX_CHARS = 90
_MAIN_INGREDIENTS = 4
_UNSUPPORTED = re.compile(
    r"\d|克|千卡|大卡|卡路里|毫克|%|百分|治|疗|药|降压|降糖|降脂|降血|抗癌|排毒|减肥|瘦身|功效|养生|过敏|保证|绝对"
)
# Nutrient words contain ingredient characters (蛋白质 → 蛋白); drop them before the ingredient check.
_NUTRIENT_WORDS = re.compile(r"蛋白质|优质蛋白|蛋白|膳食纤维|纤维|维生素|矿物质|碳水|脂肪|热量|钙质?|铁质?")

# Pantry basics are listed among ingredients but say nothing about the dish.
_PANTRY = frozenset((
    "水", "清水", "温水", "开水", "盐", "食盐", "油", "食用油", "植物油", "花生油",
    "糖", "白糖", "冰糖", "生抽", "老抽", "酱油", "料酒", "醋", "香醋", "陈醋",
    "蚝油", "鸡精", "味精", "淀粉", "淀粉水", "水淀粉", "胡椒粉", "白胡椒粉",
    "葱", "姜", "蒜", "葱花", "姜片", "姜丝", "蒜蓉", "蒜末", "小葱", "大葱",
))
# Generic vegetable words are backed by any vegetable dish in the plan.
_GENERIC_GREENS = frozenset(("青菜", "蔬菜", "绿叶菜", "时蔬", "素菜"))

Lookup = Callable[[str], RecipeCard | None]


def explain(client: ChatCompletions, plan: PlanVersion, lookup: Lookup,
            preferences: Sequence[str] = ()) -> str | None:
    cards = [(slot, lookup(slot.recipe_id)) for slot in plan.slots]
    facts = [_dish_facts(slot.dish_name, slot.role, card) for slot, card in cards]
    payload = {"菜品": facts}
    if preferences:
        payload["用户偏好"] = list(preferences)
    note = client.complete(
        [
            {
                "role": "system",
                "content": "你是家常菜搭配顾问。根据给定菜单写一两句搭配说明，60字以内，口语化。"
                "只能引用给定的菜名、做法、冷热、荤素和主料，至少提到一道菜名。"
                "不要写数字、营养含量、健康功效，不要提到菜单以外的菜或食材。只输出说明本身。",
            },
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
        max_tokens=160,
    )
    if note is None:
        return None
    note = " ".join(note.split()).strip("「」\"' ")
    problem = check(note, [slot.dish_name for slot, _ in cards], [card for _, card in cards if card])
    if problem:
        log.warning("模型搭配说明未通过核对（%s），继续使用规则回复", problem)
        return None
    return note


def check(note: str, dish_names: Sequence[str], cards: Sequence[RecipeCard]) -> str | None:
    """Return why the note is not backed by the plan, or None when it is."""
    if not 8 <= len(note) <= MAX_CHARS:
        return "长度不符"
    if _UNSUPPORTED.search(note):
        return "含数字、功效或过敏表述"
    if not any(name in note for name in dish_names):
        return "未提到方案中的菜"
    stripped = note
    for name in sorted(dish_names, key=len, reverse=True):
        stripped = stripped.replace(name, "，")
    allowed = _plan_terms(cards)
    in_dish_name = lambda word: any(word in name for name in dish_names)  # noqa: E731
    for name in _catalog_names():
        if len(name) >= 3 and name in stripped and name not in allowed and not in_dish_name(name):
            return f"提到方案外的菜「{name}」"
    stripped = _NUTRIENT_WORDS.sub("，", stripped)
    has_greens = any(card.meat_veg == "素" for card in cards)
    for term in ingredient_terms(stripped):
        if in_dish_name(term) or (term in _GENERIC_GREENS and has_greens):
            continue
        if not _covered(term, allowed):
            return f"提到方案外的食材「{term}」"
    return None


def _dish_facts(name: str, role: str, card: RecipeCard | None) -> dict:
    facts = {"菜名": name, "角色": role}
    if card is None:
        return facts
    if card.cook_method:
        facts["做法"] = "、".join(card.cook_method)
    if card.temp != "不确定":
        facts["冷热"] = card.temp
    if card.meat_veg != "不确定":
        facts["荤素"] = card.meat_veg
    skip = _PANTRY | set(load_data().seasonings)
    main = [
        item.normalized or item.name for item in card.ingredients
        if (item.normalized or item.name) not in skip
    ]
    if main:
        facts["主料"] = list(dict.fromkeys(main))[:_MAIN_INGREDIENTS]
    return facts


def _plan_terms(cards: Sequence[RecipeCard]) -> set[str]:
    data = load_data()
    terms: set[str] = set()
    for card in cards:
        for item in card.ingredients:
            for word in (item.name, item.normalized):
                if word:
                    terms.update((word, data.ingredient_alias.get(word, word)))
                    terms.update(ingredient_terms(word))
    return terms


def _covered(term: str, allowed: set[str]) -> bool:
    data = load_data()
    if term in allowed or data.ingredient_alias.get(term, term) in allowed:
        return True
    # A shorter name for a main ingredient (萝卜 for 白萝卜). Seasonings do not count,
    # otherwise 鸡精 would back an invented chicken.
    pantry = _PANTRY | set(data.seasonings)
    if any(term in word for word in allowed if word not in pantry):
        return True
    # A group word such as 「海鲜」 is fine when the plan contains one of its members.
    members = data.allergen_expansion.get(term, ())
    return any(member in allowed or any(member in word for word in allowed) for member in members)


@cache
def _catalog_names() -> frozenset[str]:
    from retrieval.pool import load_cards

    return frozenset(card.name for card in load_cards())
