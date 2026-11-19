"""Construct bounded recipe options for gaps in a library menu."""

import json
from collections import Counter
from collections.abc import Sequence
from functools import cache

from gen.adapters.chat_completions import ChatCompletions
from solver.schema import ConstraintStack, Ingredient, RecipeCard
from verify.hard_filter import violations_for_card
from verify.requirements import has_ingredient, matches_inventory

# Named options are assembled from whole ingredients with known preparation steps.
# The provider chooses an option, so its output cannot add unverified ingredients.
_STEAM = {"南瓜": 18, "土豆": 23, "胡萝卜": 18, "山药": 23, "西兰花": 14, "西葫芦": 14}
_SOUPS = (("番茄", "白菜"), ("胡萝卜", "白菜"), ("西葫芦", "番茄"), ("土豆", "胡萝卜"))


@cache
def recipe_options() -> dict[str, RecipeCard]:
    cards = []
    for number, (food, minutes) in enumerate(_STEAM.items(), start=1):
        prep = f"洗净{food}，切成均匀小块；有硬皮的先去皮。"
        cook = f"蒸锅加清水烧开，放入{food}，盖好蒸熟至筷子可轻松穿透。"
        cards.append(
            _card(
                f"new-steam-{number}", f"清蒸{food}", (food,), minutes, "热菜", "蒸", [prep, cook]
            )
        )
    for number, (first, second) in enumerate(_SOUPS, start=1):
        prep = f"洗净{first}和{second}，切成适合入口的小块，有硬皮的先去皮。"
        cook = f"锅中加入清水和{first}，煮至{first}熟透，再放入{second}煮熟。"
        cards.append(
            _card(
                f"new-soup-{number}",
                f"{first}{second}汤",
                (first, second, "清水"),
                25,
                "汤羹",
                "煮",
                [prep, cook],
            )
        )
    return {card.dish_id: card for card in cards}


def _card(dish_id, name, foods, minutes, role, method, steps) -> RecipeCard:
    return RecipeCard(
        dish_id=dish_id,
        name=f"【新拟】{name}",
        role=role,
        duration_min=minutes,
        meat_veg="素",
        temp="热",
        cook_method=[method],
        raw_label=["清淡"],
        ingredients=[
            Ingredient(
                name=food, normalized=food, amount_text="按人数调整" if food != "清水" else "适量"
            )
            for food in foods
        ],
        steps=steps,
    )


def supplement(
    client: ChatCompletions,
    stack: ConstraintStack,
    existing: Sequence[RecipeCard],
    missing_roles: Sequence[str | None],
) -> list[RecipeCard]:
    budget = stack.time_budget
    if budget.max_minutes is not None and any(card.duration_min is None for card in existing):
        return []
    blocked = {card.name.removeprefix("【新拟】") for card in existing}
    blocked.update(
        e.target.removeprefix("【新拟】") for e in stack.exclusions if e.target_type == "dish_name"
    )
    available = [
        card
        for card in recipe_options().values()
        if card.name.removeprefix("【新拟】") not in blocked
        and can_use_supplement(card, stack)
        and (
            budget.per_dish_max_minutes is None or card.duration_min <= budget.per_dish_max_minutes
        )
    ]
    need = {
        term
        for term in stack.inventory.must_use
        if not any(has_ingredient(card, term) for card in existing)
    }
    available.sort(
        key=lambda card: (-sum(has_ingredient(card, term) for term in need), card.duration_min)
    )
    remaining = (
        budget.max_minutes - sum(card.duration_min for card in existing)
        if budget.max_minutes is not None
        else None
    )
    # Construct several fully checked combinations and ask for one locally useful menu.
    options = {}
    for index, first in enumerate(available):
        ordered = [first, *available[:index], *available[index + 1 :]]
        picked = _pick(ordered, missing_roles[:4], remaining)
        if picked:
            options.setdefault(tuple(card.dish_id for card in picked), picked)
    if not options:
        return []
    ranked = sorted(
        options.values(),
        key=lambda cards: (
            -len(cards),
            -sum(any(has_ingredient(card, term) for card in cards) for term in need),
        ),
    )
    best = ranked[0]
    alternatives = [
        cards
        for cards in ranked[:5]
        if len(cards) == len(best)
        and all(
            not any(has_ingredient(card, term) for card in best)
            or any(has_ingredient(card, term) for card in cards)
            for term in need
        )
    ]
    if len(alternatives) < 2:
        return best
    choices = {str(index): cards for index, cards in enumerate(alternatives, start=1)}
    labels = {key: [card.name for card in cards] for key, cards in choices.items()}
    selection = client.complete(
        [
            {
                "role": "system",
                "content": "为当前菜单选择一组补位菜，兼顾搭配和变化。只输出选项数字。",
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "已有角色": dict(Counter(card.role for card in existing)),
                        "选项": labels,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        timeout=1.25,
    )
    return choices.get(selection, best)


def can_use_supplement(card: RecipeCard, stack: ConstraintStack) -> bool:
    hard = stack.hard
    return (
        not hard.clinical
        and not hard.religious
        and not (set(hard.forbidden_tags) - {"vegan", "spicy", "raw", "alcohol"})
        and matches_inventory(card, stack)
        and not violations_for_card(card, hard)
    )


def _pick(available, roles, remaining):
    picked = []
    for role in roles:
        for card in available:
            if (
                card not in picked
                and (role is None or card.role == role)
                and (remaining is None or card.duration_min <= remaining)
            ):
                picked.append(card)
                if remaining is not None:
                    remaining -= card.duration_min
                break
    return picked
