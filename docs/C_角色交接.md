# C：菜品角色值域交接

标准值域：`主食` / `汤羹` / `甜点` / `凉菜` / `热菜` / `其他`。

- B：普通热菜请产出 `RecipeCard(role="热菜")`；`其他` 仅用于无法判定的菜，不是热菜别名。
- D：`role_plan` 和 `PlanSlot.role` 沿用“热菜”，换菜对候选角色精确匹配。
- C：此次增加合法值，不负责从菜谱名称、步骤分类角色。

群公告（可复制）：

> 菜品 role 已统一为主食／汤羹／甜点／凉菜／热菜／其他，RecipeCard 现在支持“热菜”。B 请把普通热菜明确标为热菜，无法判定才用其他；D 继续沿用现有 role_plan 和槽位的“热菜”，无需改成人物或其它名称。此次保持 PlanSlot.role、role_plan 的字段类型，C＋D 评审后合并。

验收：`python -m pytest solver/tests/test_contract.py dialog/test_turn.py -q`。
