"""薄驱动：按用例逐轮喂 ``api.pipeline``，把每轮的 ``turn.TurnResult`` 取回来。

与 ``scripts/run_dialogue_cases.py`` 同源——那个脚本是**人工排查**用的（额外输出
``summary.md`` 和一堆 flags 供眼看）；这里只保留评测需要的部分。两者都走线上同一条
链路（``api/backend``：B 的检索 + E 的硬约束过滤），不存在"评测走简化路径"。

为什么必须 monkeypatch：``pipeline.answer()`` 只回 ``(pieces, intent)``，拿不到
槽位与约束栈；而评测要**按槽位**做硬约束与幻觉判定，所以临时把 ``pipeline.render``
换成能顺手记下 ``TurnResult`` 的包装。这是观测，不改行为：包装里仍然调用原函数。
"""

from __future__ import annotations

import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any

from api import pipeline
from dialog import turn
from solver.schema import ConstraintStack, PlanSlot


@dataclass
class TurnRun:
    """一轮的原始观测（尚未评分）。"""

    turn: int
    user: str
    intent: str | None = None
    text: str = ""
    elapsed_s: float = 0.0
    slots: tuple[PlanSlot, ...] = ()
    stack: ConstraintStack | None = None
    crashed: bool = False
    degraded: bool = False
    error: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)


class Capture:
    """包住 ``pipeline.render``，拿到每轮的 ``TurnResult``。"""

    def __init__(self) -> None:
        self.last: turn.TurnResult | None = None
        self._orig = pipeline.render

    def __enter__(self) -> Capture:
        def render(result: turn.TurnResult) -> str:
            self.last = result
            return self._orig(result)

        pipeline.render = render  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: Any) -> None:
        pipeline.render = self._orig  # type: ignore[assignment]


def fill(template: str, dishes: list[str]) -> str:
    """把 ``{dish1}`` / ``{dish2}`` 换成上一轮方案里对应位置的菜名。"""
    out = template
    for i, name in enumerate(dishes, start=1):
        out = out.replace(f"{{dish{i}}}", name)
    return out


def run_case(case: dict[str, Any], run_tag: str, *, stateless: bool = False) -> list[TurnRun]:
    """跑完一条用例的全部轮次。

    ``stateless=True`` 时每轮换一个新 session_id，逼 ``pipeline`` 从历史消息重放重建
    （契约里的兜底路径）。重建结果必须与有状态的一致，否则说明会话层有 bug。
    """
    runs: list[TurnRun] = []
    messages: list[dict[str, str]] = []
    prev_slots: list[PlanSlot] = []
    base_sid = f"{run_tag}-{case['id']}"

    with Capture() as cap:
        for t, template in enumerate(case["user_messages"], start=1):
            text_in = fill(template, [s.dish_name for s in prev_slots])
            messages.append({"role": "user", "content": text_in})
            sid = f"{base_sid}-t{t}-{uuid.uuid4().hex[:6]}" if stateless else base_sid
            cap.last = None
            t0 = time.perf_counter()
            crashed = False
            degraded = False
            error: str | None = None
            try:
                reply = pipeline.answer(list(messages), sid, case.get("profile_id"))
                text_out = "".join(str(p) for p in reply.pieces)
                intent = reply.intent
                degraded = reply.degraded
            except Exception:
                # pipeline.answer 抛异常时，HTTP 层会走 answer_text 的兜底。
                # 评测侧把"必须靠兜底才活得下来"当作失败信号记下来（红线③）。
                text_out = ""
                intent = None
                crashed = True
                error = traceback.format_exc(limit=6)
            elapsed = time.perf_counter() - t0

            result = cap.last
            slots = tuple(result.plan.slots) if result is not None and result.plan is not None else ()
            runs.append(
                TurnRun(
                    turn=t,
                    user=text_in,
                    intent=intent,
                    text=text_out,
                    elapsed_s=elapsed,
                    slots=slots,
                    stack=result.stack if result is not None else None,
                    crashed=crashed,
                    degraded=degraded,
                    error=error,
                    notes=tuple(result.notes) if result is not None else (),
                )
            )
            messages.append({"role": "assistant", "content": text_out})
            prev_slots = list(slots)

    return runs
