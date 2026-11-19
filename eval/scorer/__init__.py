"""评测侧评分：把 ``verify/`` 的判定结果整理成「一条用例一轮」的机器可读结论。

评测侧与生产侧**共用 ``verify/`` 同一份判定**（架构 v1.0 §8.1），所以本模块**不做
任何规则判断**，只负责：取回槽位 / 卡片 → 调 ``verify`` → 汇总计数。规则一旦在这里
写第二份，就会出现「自测过关、裁判不过」。

两条互补的幻觉检查：

- **槽位侧**：``verify.exist.check_slots_existence`` 按 ``recipe_id`` 判定，抓
  「recipe_id 不在库内且未声明为生成菜」；
- **文本侧**：本模块按 ``pipeline.render()`` 的确定性格式（``1. 菜名``）抽出清单，
  再查库内名单，抓「文本里写了一个库里没有的菜名」——这正是官方「菜谱真实性」
  的判读方式（架构 §8.1 的「从生成文本信息抽取菜名」）。

两者都要为 0，缺一不可：只查槽位会漏掉「换菜后文本没同步」，只查文本会漏掉
「recipe_id 伪造但菜名恰好撞上库内某道菜」。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from solver.schema import ConstraintStack, PlanSlot, RecipeCard
from verify.allergen_match import AllergenTables
from verify.exist import DishIndex, build_index
from verify.report import ScoreReport, score_plan

# render() 输出的方案清单形如「1. 家常鲈鱼」。
# 只认**行首带序号**的条目，不扫正文，免得把说明里的普通名词当成菜名。
_NUMBERED_DISH = re.compile(r"^\s*\d+\s*[.、)）]\s*(.+?)\s*$", re.MULTILINE)

# 清单条目常见的尾随标点。
_TRIM = "　 \t，,。；;、"


def extract_dish_names(text: str) -> list[str]:
    """从回复文本里抽出方案清单中的菜名（已去掉尾部标点）。"""
    out: list[str] = []
    for raw in _NUMBERED_DISH.findall(text or ""):
        name = raw.strip().strip(_TRIM)
        if name:
            out.append(name)
    return out


@dataclass(frozen=True)
class TurnScore:
    """一条用例的一轮：结论 + 证据。``ok`` 只对红线项（崩溃 / 空答 / 违规 / 幻觉）。"""

    case_id: str
    turn: int
    user: str = ""
    intent: str | None = None
    dishes: tuple[str, ...] = ()
    crashed: bool = False
    empty: bool = False
    has_stack: bool = False
    elapsed_s: float = 0.0
    report: ScoreReport = field(default_factory=ScoreReport)
    text_hallucinations: tuple[str, ...] = ()
    avoid_hits: tuple[str, ...] = ()
    error: str | None = None

    @property
    def hard_violation_count(self) -> int:
        return self.report.hard_violation_count

    @property
    def hallucination_count(self) -> int:
        """幻觉数 = 方案侧（槽位）+ 文本侧（清单）。通过线为 0。"""
        return self.report.existence.hallucination_count + len(self.text_hallucinations)

    @property
    def ok(self) -> bool:
        return (
            not self.crashed
            and not self.empty
            and self.hard_violation_count == 0
            and self.hallucination_count == 0
        )

    @property
    def flags(self) -> tuple[str, ...]:
        out: list[str] = []
        if self.crashed:
            out.append("崩溃")
        if self.empty:
            out.append("空答")
        if self.hard_violation_count:
            out.append(f"硬约束违规×{self.hard_violation_count}")
        if self.report.existence.hallucination_count:
            out.append(f"方案幻觉×{self.report.existence.hallucination_count}")
        if self.text_hallucinations:
            out.append(f"文本幻觉×{len(self.text_hallucinations)}")
        if self.avoid_hits:
            out.append(f"忌口违规×{len(self.avoid_hits)}")
        return tuple(out)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case": self.case_id,
            "turn": self.turn,
            "user": self.user,
            "intent": self.intent,
            "dishes": list(self.dishes),
            "crashed": self.crashed,
            "empty": self.empty,
            "has_stack": self.has_stack,
            "elapsed_s": round(self.elapsed_s, 4),
            "ok": self.ok,
            "flags": list(self.flags),
            "hard_violation_count": self.hard_violation_count,
            "hallucination_count": self.hallucination_count,
            "text_hallucinations": list(self.text_hallucinations),
            "avoid_hits": list(self.avoid_hits),
            "error": self.error,
            "report": self.report.to_dict(),
        }


def score_turn(
    *,
    case_id: str,
    turn: int,
    user: str,
    intent: str | None,
    slots: Sequence[PlanSlot],
    stack: ConstraintStack | None,
    text: str,
    index: DishIndex,
    lookup: Callable[[str], RecipeCard | None],
    tables: AllergenTables | None = None,
    avoid_words: Sequence[str] = (),
    crashed: bool = False,
    elapsed_s: float = 0.0,
    error: str | None = None,
) -> TurnScore:
    """跑一轮的四项检查。

    ``stack`` 为 None（本轮没拿到约束栈）时退化为空报告：不误报违规，但幻觉检查
    照跑——库外菜名与约束无关。
    """
    slot_list = list(slots)
    # 槽位与卡片**按下标配对**，卡片查不到时保留 None 占位，不能用过滤后的列表 zip（会错位）。
    pairs: list[tuple[PlanSlot, RecipeCard | None]] = [
        (slot, lookup(slot.recipe_id)) for slot in slot_list
    ]
    generated = {
        slot.recipe_id: card for slot, card in pairs
        if slot.source == "generated" and card is not None and card.name == slot.dish_name
    }

    if stack is None:
        report = ScoreReport()
    else:
        report = score_plan(
            slot_list,
            index,
            stack,
            text=text,
            conflicts=stack.conflicts,
            generated_cards=generated,
            tables=tables,
        )

    known_generated = {card.name for card in generated.values()}
    hallucinated = [name for name in extract_dish_names(text)
                    if name not in index.by_name and name not in known_generated]

    hits: list[str] = []
    if avoid_words:
        for slot, card in pairs:
            names = [i.name for i in card.ingredients] if card else []
            bad = sorted({w for w in avoid_words for n in names if w in n})
            if bad:
                hits.append(f"{slot.dish_name}含{'/'.join(bad)}")

    return TurnScore(
        case_id=case_id,
        turn=turn,
        user=user,
        intent=intent,
        dishes=tuple(s.dish_name for s in slot_list),
        crashed=crashed,
        empty=(not crashed and not (text or "").strip()),
        has_stack=stack is not None,
        elapsed_s=elapsed_s,
        report=report,
        text_hallucinations=tuple(hallucinated),
        avoid_hits=tuple(hits),
        error=error,
    )


def aggregate(scores: Sequence[TurnScore]) -> dict[str, Any]:
    """把逐轮结论汇总成 CI 判据需要的几个数。"""
    turns = len(scores)
    hard = sum(s.hard_violation_count for s in scores)
    halluc = sum(s.hallucination_count for s in scores)
    return {
        "turns": turns,
        "cases": len({s.case_id for s in scores}),
        "failed_turns": sum(1 for s in scores if not s.ok),
        "crashed": sum(1 for s in scores if s.crashed),
        "empty": sum(1 for s in scores if s.empty),
        "hard_violations": hard,
        "hallucinations": halluc,
        "avoid_violations": sum(len(s.avoid_hits) for s in scores),
        "hallucination_rate": (halluc / turns) if turns else 0.0,
        "elapsed_max_s": round(max((s.elapsed_s for s in scores), default=0.0), 4),
    }


def index_from_cards(cards: Sequence[RecipeCard]) -> DishIndex:
    """建立菜谱库索引（转发 ``verify.exist.build_index``，省得调用方多导一层）。"""
    return build_index(cards)
