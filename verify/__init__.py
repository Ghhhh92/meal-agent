"""硬约束过滤与校验器（E 负责，C + E 双人审，CODEOWNERS 保护）。

「把过敏菜删掉」（前置过滤）和「检查有没有过敏菜」（生成后复查）是同一个
逻辑的正反两面，合并成一份实现，禁止分叉（D1 任务卡 E1、架构 v1.0 §3.2.1）。

模块划分（架构 v1.0 §3.2 分层模块表）：

- ``allergen_match``  过敏原归一 + 匹配的唯一实现，两个方向共用这一个判定
- ``hard_filter``     L2 前置硬约束过滤：检索之前把违规候选剔掉（在线关键路径）
- ``hard``            L5 生成后复查：方案 / 生成文本里有没有违规菜
- ``exist``           L5 菜谱存在性校验：库内 / 生成 / 未匹配 三类清单
- ``reason``          L5 must_surface 冲突是否已出现在生成文本中
- ``nutrition``       营养偏差：倾向向量 vs 需求向量的偏离度
- ``report``          评分输出格式：四项检查合成一份机器可读报告

用法（接线示例，供 A / D 集成）::

    from retrieval import pool
    from verify import hard_filter

    pipeline.BACKEND = turn.Backend(
        pool=lambda stack: hard_filter.filter_candidates(pool.candidates(stack), stack),
        slot_check=...,
        recipes=...,
    )
"""

from verify.allergen_match import AllergenTables, expand_allergens, load_tables
from verify.hard_filter import Violation, filter_candidates, violations_for_card

__all__ = [
    "AllergenTables",
    "Violation",
    "expand_allergens",
    "filter_candidates",
    "load_tables",
    "violations_for_card",
]
