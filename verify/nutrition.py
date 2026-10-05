"""营养偏差校验（架构 §8.1 复刻项之三）：倾向向量 vs 需求向量的偏离度。

官方口径不做精确营养核算，用六维倾向分（−2..+2，contracts/recipe_card.md §2）。
本模块把「方案整桌的倾向均值」与「约束推出的需求目标」逐维比对：

- 需求目标只从 ``hard.clinical`` 推出（确定性来源，不猜软偏好）：
    sodium/sugar/purine/fat：low → 目标 −1，strict_low → 目标 −2
    protein/fiber：high → 目标 +1，low → 目标 −1
- 整桌倾向 = 已选菜该维倾向的均值（null 不计入；全 null 则该维「证据不足」）；
- 偏差 = 均值 − 目标，|偏差| ≤ 1 判达标。

当前 ``data/processed/recipe_cards.json`` 的营养倾向全为 null（规则未冻结，
B 待交付），所以对真实数据本校验一律给出「证据不足、不判偏差」——
这是如实报告，不是放行：倾向数据落地后同一套规则立即生效。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from solver.schema import ConstraintStack, HardConstraints, RecipeCard

NUTRITION_DIMS = ("钠", "糖", "嘌呤", "脂", "纤维", "蛋白")

_CLINICAL_TO_DIM = {
    "sodium": "钠",
    "sugar": "糖",
    "purine": "嘌呤",
    "fat": "脂",
    "protein": "蛋白",
    "fiber": "纤维",
}

# 临床等级 → 需求目标分。harmful 四维越低越好；protein/fiber 按等级取 ±。
_TARGET_HARMFUL = {"low": -1, "strict_low": -2}
_TARGET_BENEFICIAL = {"high": 1, "low": -1}

TOLERANCE = 1.0


@dataclass(frozen=True)
class DimDeviation:
    """单维偏差：目标、实际均值、偏差、是否达标、参与统计的菜数。"""

    dim: str
    target: float
    actual: float | None
    deviation: float | None
    within_tolerance: bool | None  # None = 证据不足
    sample_size: int


@dataclass(frozen=True)
class NutritionReport:
    """营养偏差报告：逐维明细 + 整体结论。"""

    dims: tuple[DimDeviation, ...] = field(default_factory=tuple)
    note: str = ""

    @property
    def ok(self) -> bool:
        """无目标或全部证据不足都算通过；有任一维明确超标才算不通过。"""
        return all(d.within_tolerance is not False for d in self.dims)

    @property
    def evaluated_dims(self) -> int:
        return sum(1 for d in self.dims if d.within_tolerance is not None)


def _hard_of(source: ConstraintStack | HardConstraints) -> HardConstraints:
    return source.hard if isinstance(source, ConstraintStack) else source


def clinical_targets(hard: HardConstraints) -> dict[str, float]:
    """从临床约束推出各营养维的需求目标分。无临床约束 → 空表（不评偏差）。"""
    targets: dict[str, float] = {}
    for key, level in hard.clinical.items():
        dim = _CLINICAL_TO_DIM.get(key)
        if dim is None:
            continue
        if dim in ("蛋白", "纤维"):
            if level in _TARGET_BENEFICIAL:
                targets[dim] = float(_TARGET_BENEFICIAL[level])
        elif level in _TARGET_HARMFUL:
            targets[dim] = float(_TARGET_HARMFUL[level])
    return targets


def nutrition_deviation(
    cards: Iterable[RecipeCard],
    source: ConstraintStack | HardConstraints,
) -> NutritionReport:
    """对已选菜集合评估营养偏差。无临床目标时不评（ok=True，note 说明）。"""
    hard = _hard_of(source)
    targets = clinical_targets(hard)
    card_list = list(cards)

    if not targets:
        return NutritionReport(note="无临床约束，未设定营养目标，不评偏差。")

    dims: list[DimDeviation] = []
    for dim, target in sorted(targets.items()):
        values = [
            tendency
            for card in card_list
            if (tendency := card.nutrition_tendency.get(dim)) is not None
        ]
        if not values:
            dims.append(
                DimDeviation(
                    dim=dim,
                    target=target,
                    actual=None,
                    deviation=None,
                    within_tolerance=None,
                    sample_size=0,
                )
            )
            continue
        actual = sum(values) / len(values)
        deviation = actual - target
        dims.append(
            DimDeviation(
                dim=dim,
                target=target,
                actual=round(actual, 3),
                deviation=round(deviation, 3),
                within_tolerance=abs(deviation) <= TOLERANCE,
                sample_size=len(values),
            )
        )

    insufficient = all(d.within_tolerance is None for d in dims)
    note = "全部维度倾向数据缺失，证据不足、不判偏差。" if insufficient else ""
    return NutritionReport(dims=tuple(dims), note=note)
