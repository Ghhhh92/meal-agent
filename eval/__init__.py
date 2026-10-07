"""评测与回归工装（架构 v1.0 §8）。

- ``cases/``   自拟评测集（JSON），官方 20 组不在此处复制，直接读 ``data/raw/dialogue_cases_20.json``
- ``scorer/``  评分：把 ``verify/`` 的判定汇总成机器可读结论
- ``driver.py`` 薄驱动：逐轮喂 ``api.pipeline``，取回槽位与约束栈
- ``runner.py`` 入口：``python -m eval.runner --suite hard|existence --llm mock``
- ``reports/`` 跑批产物（可复现，不进 Git）
"""
