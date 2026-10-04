# C：打分与基础组菜交接

## 接口与责任

两个公开函数签名不变：`score_candidates(candidates, constraints)` → `list[ScoredRecipe]`，`compose_plan(candidates, constraints, version=1)` → `MealPlan`。

输入必须是 B 的标准菜谱卡片及 E 已过滤的安全候选。求解器不做 IO、HTTP、模型调用或过敏过滤，不修改输入。输出分项分数、推荐理由、惩罚编码和实际方案指标；单菜排序信号不保证整桌比例或总时长达标。

B：角色请按六值域产出；口味证据来自 `raw_label` 及已有营养倾向，菜名不用于猜测口味。D：初次组菜后须将 `meal.conflicts` 写入当前栈，该接线已随此改动补齐。E：校验硬约束、菜谱存在性；空池返回空槽位。

## 第一版行为

- 菜数：角色配额优先，其次显式菜数，最后默认。1–3 人 3 道，4 人 4 道，5 人 5 道，6–20 人 6 道。
- 有角色计划只填同角色，缺货返回部分方案，记录资源冲突并向用户展示；不跨角色补菜。无角色计划按分数选菜。
- 按原始菜名及 ID 去重；同分优先新增烹饪方式，再保留输入顺序。输出槽位连续编号，便于 D 后续追加槽位。
- 总时长为已选菜主动烹饪时长之和，任一道未知则为 null；不声称并行烹饪或提前备料能缩短时间。
- 空池沿用 API 无候选降级，不额外产生重复的缺货说明。
- 不包含多人冲突消解、迭代优化、放宽软条件或生成补菜。

## 打分口径

口味每维 `10 × 偏好权重 × 证据方向`，方向为 −1/0/+1。维度为 spicy、sweet、sodium、sour、oil、umami、light；证据词表见 `solver/scoring.py`，辣／椒麻、甜／蜜汁、咸／椒盐、酸、油腻／口味较重／浓郁等与 D 的现有词义一致。明确否定标签优先，无标签不能推断“不辣”。营养倾向的糖／钠／脂可补充对应维度证据，阈值为 ±1；脂倾向 ≥1 反对清淡。未知维度的偏好不计分。

荤素与冷热贡献为 `4 × (2 × 目标占比 − 1)`；未知类别或无效比例为零。方式贡献为 `2 × min(不同方式数, min_distinct) / min_distinct`。时间优先单菜上限，否则采用总上限作为比较基准：`4 × clamp(1 − 时长/上限, −1, 1)`，未知时长 −2，未设上限为零。同名菜基础分最高者免罚，同分取输入第一项，其余 −20。

`component_scores` 总和即 `score`。正贡献编码 `match:<分项>`，负贡献编码 `penalty:<分项>`；口味分项如 `taste.spicy`。重复候选罚分为 `penalty:duplicate_name`。

构造示例：香辣荤热菜、炒、10 分钟，偏好 spicy=1、单菜上限20分钟，默认荤素3:2、冷热1:4：

| 分项 | 得分 |
|---|---:|
| taste.spicy | 10 |
| 其它口味维度 | 0 |
| meat_veg | 0.8 |
| temperature | 2.4 |
| method_diversity | 1 |
| time | 2 |
| duplicate_name | 0 |
| **总分** | **16.2** |

## 可复现验收

先在隔离虚拟环境安装测试依赖（不要求安装 GPU 依赖）：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install pytest 'pydantic~=2.9' 'fastapi~=0.115' 'httpx~=0.28' ruff
.venv/bin/python -m pytest solver/tests -q
.venv/bin/python -m pytest dialog api -q
.venv/bin/python -m pytest -q -o addopts=''
.venv/bin/ruff check $(git ls-files '*.py')
```

人数验收（独立四条命令；输出 slots 数量和角色）：

```bash
.venv/bin/python -m pytest 'solver/tests/test_compose.py::test_people_defaults[1-3]' -s -q
.venv/bin/python -m pytest 'solver/tests/test_compose.py::test_people_defaults[2-3]' -s -q
.venv/bin/python -m pytest 'solver/tests/test_compose.py::test_people_defaults[3-3]' -s -q
.venv/bin/python -m pytest 'solver/tests/test_compose.py::test_people_defaults[6-6]' -s -q
```

偏好反转、角色配额和缺货：

```bash
.venv/bin/python -m pytest solver/tests/test_scoring.py::test_preference_reversal_changes_top1 -s -q
.venv/bin/python -m pytest solver/tests/test_compose.py::test_role_plan_takes_precedence_and_preserves_quota_order -q
.venv/bin/python -m pytest solver/tests/test_compose.py::test_shortage_is_surfaced_without_cross_role_substitution -s -q
.venv/bin/python -m pytest api/test_pipeline.py::test_role_shortage_is_rendered_with_partial_plan -q
```

本次人数实测：1／2／3／6 人分别产生 3／3／3／6 道。默认未设角色模板，测试池角色依次是凉菜／热菜／汤羹，6 人依次重复该组合。

三个偏好反转均从“辣荤热菜”切换到“清淡素凉菜”。指定凉菜1＋热菜2＋汤羹1可以准确组出四槽；缺凉菜与汤时输出两道热菜，并展示：

> 当前符合条件的菜谱不足，缺少凉菜1道、汤羹1道；先提供已满足的部分方案。

公网 Mock 只用于验证客户端连通性，不是上述求解器验收的后端。
