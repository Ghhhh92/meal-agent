"""菜谱存在性校验（L5）：官方评测用信息抽取判断「菜谱真实性」（架构 §8.1）。

输出三类清单：库内 / 生成 / 未匹配。未匹配即幻觉，评测通过线为 0（§8.2）。

两个入口：

- ``check_slots_existence``  结构化方案（pipeline 自检）：按 recipe_id 判定，
  ``source="generated"`` 是合法的库外生成（官方 08/14：不扣分、加分），
  但 recipe_id 在库内而菜名对不上要标 ``name_mismatch``——那通常意味着
  换菜后文本没同步，是另一类幻觉；
- ``check_text_existence``   自由文本（评测侧复刻）：按菜名子串抽取，
  最长优先、占用区间不重叠（防「红烧狮子头」同时命中「狮子头」）。
  文本里抽不出的未知菜名无法凭空枚举，``unmatched`` 只统计调用方
  显式声明却找不到的生成菜名。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from solver.schema import PlanSlot, RecipeCard


@dataclass(frozen=True)
class DishIndex:
    """菜谱库索引：按名 / 按 ID 双路。重名菜（实测 75 个）按名映射到多个 ID。"""

    by_name: Mapping[str, tuple[str, ...]]
    by_id: Mapping[str, RecipeCard]


@dataclass(frozen=True)
class Mention:
    """文本中命中的一道库内菜：菜名 + 全部同名 ID。"""

    name: str
    dish_ids: tuple[str, ...]


@dataclass(frozen=True)
class SlotIssue:
    """一个槽位的存在性问题。"""

    slot_id: str
    dish_name: str
    recipe_id: str
    kind: str  # "unmatched" | "name_mismatch"
    note: str


@dataclass(frozen=True)
class ExistenceReport:
    """存在性校验输出：库内 / 生成 / 未匹配 三类 + 问题清单。"""

    in_library: tuple[Mention, ...] = ()
    generated: tuple[str, ...] = ()
    unmatched: tuple[str, ...] = ()
    issues: tuple[SlotIssue, ...] = ()

    @property
    def hallucination_count(self) -> int:
        """幻觉数 = 未匹配 + 名实不符。评测通过线为 0。"""
        return len(self.unmatched) + sum(1 for i in self.issues if i.kind == "name_mismatch")

    @property
    def ok(self) -> bool:
        return self.hallucination_count == 0


def build_index(cards: Iterable[RecipeCard]) -> DishIndex:
    by_name: dict[str, list[str]] = {}
    by_id: dict[str, RecipeCard] = {}
    for card in cards:
        by_name.setdefault(card.name, []).append(card.dish_id)
        by_id[card.dish_id] = card
    return DishIndex(
        by_name={name: tuple(ids) for name, ids in by_name.items()},
        by_id=by_id,
    )


def check_text_existence(
    text: str,
    index: DishIndex,
    generated_names: Iterable[str] = (),
) -> ExistenceReport:
    """从生成文本里抽取菜名并分类。菜名按长度降序匹配，区间不重叠。"""
    occupied: list[tuple[int, int]] = []

    def _free(start: int, end: int) -> bool:
        return all(end <= s or start >= e for s, e in occupied)

    in_library: list[Mention] = []
    for name in sorted(index.by_name, key=len, reverse=True):
        start = 0
        while True:
            pos = text.find(name, start)
            if pos < 0:
                break
            if _free(pos, pos + len(name)):
                occupied.append((pos, pos + len(name)))
                in_library.append(Mention(name=name, dish_ids=index.by_name[name]))
                break
            start = pos + 1

    generated: list[str] = []
    unmatched: list[str] = []
    for name in generated_names:
        (generated if name in text else unmatched).append(name)

    return ExistenceReport(
        in_library=tuple(sorted(in_library, key=lambda m: m.name)),
        generated=tuple(generated),
        unmatched=tuple(unmatched),
    )


def check_slots_existence(
    slots: Iterable[PlanSlot],
    index: DishIndex,
) -> ExistenceReport:
    """按方案槽位判定存在性（pipeline 自检入口）。"""
    in_library: list[Mention] = []
    generated: list[str] = []
    issues: list[SlotIssue] = []

    for slot in slots:
        card = index.by_id.get(slot.recipe_id)
        if card is not None:
            in_library.append(Mention(name=slot.dish_name, dish_ids=(slot.recipe_id,)))
            if card.name != slot.dish_name:
                issues.append(
                    SlotIssue(
                        slot_id=slot.slot_id,
                        dish_name=slot.dish_name,
                        recipe_id=slot.recipe_id,
                        kind="name_mismatch",
                        note=f"库内 {slot.recipe_id} 名为「{card.name}」，方案写的是「{slot.dish_name}」",
                    )
                )
        elif slot.source == "generated":
            generated.append(slot.dish_name)
        else:
            issues.append(
                SlotIssue(
                    slot_id=slot.slot_id,
                    dish_name=slot.dish_name,
                    recipe_id=slot.recipe_id,
                    kind="unmatched",
                    note=f"recipe_id「{slot.recipe_id}」不在库内，且未声明为生成菜",
                )
            )

    return ExistenceReport(
        in_library=tuple(in_library),
        generated=tuple(generated),
        unmatched=tuple(i.dish_name for i in issues if i.kind == "unmatched"),
        issues=tuple(issues),
    )
