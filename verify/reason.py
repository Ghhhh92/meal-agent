"""must_surface 冲突复查（L5，架构 v1.0 §3.2 `verify/reason`）。

契约 R4 + §6 校验清单第 7 条：所有 ``must_surface=true`` 的 conflict 必须出现
在生成文本中——这是「交互自然度」的机器判据，也是「需求矛盾」评分项的
直接失分点。遗漏 → 上游触发一次局部修复。

判定规则（v1，确定性、可复现）：

1. ``resolution_note`` 整句（去空白）出现在文本里 → 已说明；
2. 否则按标点切分子句，任一 **≥6 字** 的子句出现在文本里 → 视为已说明
   （生成层允许改写措辞，但关键信息点必须保住一个）；
3. 都不满足 → 记入遗漏清单。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from solver.schema import Conflict

_CLAUSE_SPLIT = re.compile(r"[，。；、！？\s,.;!?]+")
_MIN_CLAUSE_LEN = 6


def missing_surface(text: str, conflicts: Iterable[Conflict]) -> list[Conflict]:
    """返回 must_surface=true 但未在文本中说明的冲突（空列表 = 全部已说明）。"""
    return [
        conflict
        for conflict in conflicts
        if conflict.must_surface and not _surfaced(text, conflict)
    ]


def _surfaced(text: str, conflict: Conflict) -> bool:
    note = re.sub(r"\s+", "", conflict.resolution_note)
    if not note:
        return False
    if note in text:
        return True
    return any(
        len(clause) >= _MIN_CLAUSE_LEN and clause in text
        for clause in _CLAUSE_SPLIT.split(note)
    )
