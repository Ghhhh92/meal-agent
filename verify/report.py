"""评分输出格式（D1 任务卡 E1 第 2 条）：四项检查合成一份机器可读报告。

复刻官方确定性评分项（架构 §8.1）：

- 硬约束校验：每违反一处扣 5 分（``hard.penalty = 5 × 违规处数``）；
- 菜谱存在性：幻觉数必须为 0（``existence.hallucination_count``）；
- 营养偏差：倾向 vs 需求的偏离度（``nutrition``）；
- must_surface 冲突说明（``surface.missing``，交互自然度的机器判据）。

``passed`` 口径与回归流水线通过线一致（架构 §8.2/§8.5）：
硬约束违规 = 0 且 幻觉数 = 0。报告 ``to_dict()`` 可直接落盘为
``eval/reports/eval_report_{date}.md`` 的数据源。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from solver.schema import Conflict, PlanSlot, RecipeCard
from verify.allergen_match import AllergenTables
from verify.exist import DishIndex, ExistenceReport, check_slots_existence
from verify.hard import CardViolation, check_slots
from verify.nutrition import NutritionReport, nutrition_deviation
from verify.reason import missing_surface

PENALTY_PER_VIOLATION = 5


@dataclass(frozen=True)
class ScoreReport:
    """一次方案评分的完整输出。``passed`` 只对硬约束与幻觉，其余为参考项。"""

    hard_violations: tuple[CardViolation, ...] = ()
    existence: ExistenceReport = field(default_factory=ExistenceReport)
    nutrition: NutritionReport = field(default_factory=NutritionReport)
    missing_surface: tuple[Conflict, ...] = ()

    @property
    def hard_violation_count(self) -> int:
        return sum(len(v.violations) for v in self.hard_violations)

    @property
    def penalty(self) -> int:
        return PENALTY_PER_VIOLATION * self.hard_violation_count

    @property
    def passed(self) -> bool:
        return self.hard_violation_count == 0 and self.existence.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "hard": {
                "violation_count": self.hard_violation_count,
                "penalty": self.penalty,
                "violations": [
                    {
                        "dish_name": v.dish_name,
                        "dish_id": v.dish_id,
                        "violations": [
                            {
                                "kind": item.kind,
                                "constraint": item.constraint,
                                "evidence": item.evidence,
                            }
                            for item in v.violations
                        ],
                    }
                    for v in self.hard_violations
                ],
            },
            "existence": {
                "in_library": [m.name for m in self.existence.in_library],
                "generated": list(self.existence.generated),
                "unmatched": list(self.existence.unmatched),
                "hallucination_count": self.existence.hallucination_count,
                "issues": [
                    {
                        "slot_id": i.slot_id,
                        "dish_name": i.dish_name,
                        "kind": i.kind,
                        "note": i.note,
                    }
                    for i in self.existence.issues
                ],
            },
            "nutrition": {
                "ok": self.nutrition.ok,
                "evaluated_dims": self.nutrition.evaluated_dims,
                "note": self.nutrition.note,
                "dims": [
                    {
                        "dim": d.dim,
                        "target": d.target,
                        "actual": d.actual,
                        "deviation": d.deviation,
                        "within_tolerance": d.within_tolerance,
                        "sample_size": d.sample_size,
                    }
                    for d in self.nutrition.dims
                ],
            },
            "surface": {
                "missing_count": len(self.missing_surface),
                "missing": [c.conflict_id for c in self.missing_surface],
            },
        }


def score_plan(
    slots: Iterable[PlanSlot],
    index: DishIndex,
    source,
    *,
    text: str | None = None,
    conflicts: Iterable[Conflict] = (),
    generated_cards: Mapping[str, RecipeCard] | None = None,
    tables: AllergenTables | None = None,
) -> ScoreReport:
    """对一个方案跑全部四项检查。

    - ``slots``：方案槽位；``index``：菜谱库索引；``source``：约束栈或硬约束；
    - ``text``：生成文本（给了才做 must_surface 复查）；
    - ``generated_cards``：库外生成菜的卡片（生成菜同样必须过硬约束，契约 §3.9）。
    """
    slot_list = list(slots)
    hard_results = check_slots(
        slot_list, index, source, tables=tables, generated_cards=generated_cards
    )
    existence = check_slots_existence(slot_list, index)

    cards: list[RecipeCard] = []
    generated_cards = generated_cards or {}
    for slot in slot_list:
        card = index.by_id.get(slot.recipe_id) or generated_cards.get(slot.recipe_id)
        if card is not None:
            cards.append(card)
    nutrition = nutrition_deviation(cards, source)

    missing: tuple[Conflict, ...] = ()
    if text is not None:
        missing = tuple(missing_surface(text, conflicts))

    return ScoreReport(
        hard_violations=tuple(hard_results),
        existence=existence,
        nutrition=nutrition,
        missing_surface=missing,
    )
