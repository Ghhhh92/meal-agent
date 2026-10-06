"""菜数口径：一桌出几道菜。dialog/constraint、dialog/patch、dialog/turn 共用这一份。

    用户说了「四菜一汤」「三个菜」 → 以 role_plan 为准，其次 dish_count（契约 §6 第 4 条）
    没说                           → 按餐次和人数给默认值，不写进约束栈

默认值不写进栈，是为了后面改人数、改餐次时还能跟着变：写进去就成了「用户说过三道菜」，
人数从 2 改到 6 也不会补菜，同样的条件换个说法顺序结果就不一样。
"""

from solver.compose import DEFAULT_DISH_COUNT
from solver.schema import StructureConstraints

# 早餐、下午茶、夜宵吃得少：1–2 人两道，人多三道。
LIGHT_MEALS = frozenset({"早餐", "下午茶", "夜宵"})
LIGHT_MEAL_COUNT = 2
# 正餐：至少 3 道，一人一道，最多 6 道（与 solver/compose 的默认规则一致）。
MAX_DEFAULT_COUNT = 6


def explicit_count(structure: StructureConstraints) -> int | None:
    """用户说过的菜数；没说过返回 None。"""
    return sum(structure.role_plan.values()) if structure.role_plan else structure.dish_count


def default_count(structure: StructureConstraints) -> int:
    if structure.meal_slot in LIGHT_MEALS or structure.service_style == "单人简餐":
        return LIGHT_MEAL_COUNT if structure.people <= 2 else LIGHT_MEAL_COUNT + 1
    return max(DEFAULT_DISH_COUNT, min(structure.people, MAX_DEFAULT_COUNT))


def target_count(structure: StructureConstraints) -> int:
    return explicit_count(structure) or default_count(structure)
