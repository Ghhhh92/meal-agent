"""生成后硬约束复查（L5）：方案 / 生成文本里有没有违规菜。

与前置过滤 ``verify/hard_filter.py`` 共用 ``violations_for_card`` 这一个判定，
不另写第二份匹配逻辑（D1 任务卡 E1）。

三个入口，按调用方手里有什么选：

- ``check_cards``  拿到卡片（检索/求解链路）：逐张复查；
- ``check_slots``  拿到方案槽位（pipeline 自检）：先经 ``exist`` 解析成卡片再复查，
                   ``source="generated"`` 的生成菜同样必须过检（契约 §3.9 硬性要求）；
- ``check_text``   只有生成文本（评测侧复刻）：库内菜查卡片，库外菜做过敏原
                   原子名子串兜底扫描。

任何违规 → 上游触发一次局部修复；仍失败则安全降级，不输出违规菜品
（架构 v1.0 §11 降级路径）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from solver.schema import ConstraintStack, HardConstraints, PlanSlot, RecipeCard
from verify.allergen_match import AllergenTables, text_hits
from verify.exist import DishIndex, check_text_existence
from verify.hard_filter import Violation, violations_for_card


@dataclass(frozen=True)
class CardViolation:
    """一道菜的复查结果：哪道菜、违反了哪些硬约束。"""

    dish_name: str
    dish_id: str | None
    violations: tuple[Violation, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return not self.violations


def _hard_of(source: ConstraintStack | HardConstraints) -> HardConstraints:
    return source.hard if isinstance(source, ConstraintStack) else source


def check_cards(
    cards: Iterable[RecipeCard],
    source: ConstraintStack | HardConstraints,
    tables: AllergenTables | None = None,
) -> list[CardViolation]:
    """逐张复查卡片，只返回有违规的（空列表 = 全部通过）。"""
    hard = _hard_of(source)
    results: list[CardViolation] = []
    for card in cards:
        violations = violations_for_card(card, hard, tables)
        if violations:
            results.append(
                CardViolation(
                    dish_name=card.name, dish_id=card.dish_id, violations=tuple(violations)
                )
            )
    return results


def check_slots(
    slots: Iterable[PlanSlot],
    index: DishIndex,
    source: ConstraintStack | HardConstraints,
    tables: AllergenTables | None = None,
    generated_cards: Mapping[str, RecipeCard] | None = None,
) -> list[CardViolation]:
    """复查方案槽位。recipe_id 不在库内且未提供生成卡片的槽位跳过（归 exist.py 管）。"""
    hard = _hard_of(source)
    generated_cards = generated_cards or {}
    results: list[CardViolation] = []
    for slot in slots:
        card = index.by_id.get(slot.recipe_id) or generated_cards.get(slot.recipe_id)
        if card is None:
            continue
        violations = violations_for_card(card, hard, tables)
        if violations:
            results.append(
                CardViolation(
                    dish_name=slot.dish_name, dish_id=slot.recipe_id, violations=tuple(violations)
                )
            )
    return results


def check_text(
    text: str,
    index: DishIndex,
    source: ConstraintStack | HardConstraints,
    tables: AllergenTables | None = None,
) -> list[CardViolation]:
    """只拿到生成文本时的复查（评测侧复刻官方「每违反扣 5 分」的判定）。

    库内菜：按卡片精确复查（与在线过滤同一份判定）；
    库外菜：无法取食材清单，退化为过敏原原子名子串扫描，source 标 "text"。
    """
    hard = _hard_of(source)
    results: list[CardViolation] = []

    existence = check_text_existence(text, index)
    for mention in existence.in_library:
        for dish_id in mention.dish_ids:
            card = index.by_id[dish_id]
            violations = violations_for_card(card, hard, tables)
            if violations:
                results.append(
                    CardViolation(
                        dish_name=mention.name, dish_id=dish_id, violations=tuple(violations)
                    )
                )
                break  # 同名重名菜只报一次，证据取第一张违规卡

    for hit in text_hits(text, hard.allergens, tables):
        results.append(
            CardViolation(
                dish_name="(文本直接提及)",
                dish_id=None,
                violations=(
                    Violation(kind="allergen", constraint=hit.allergen, evidence=hit.evidence),
                ),
            )
        )
    return results
