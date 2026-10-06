# 契约：菜谱卡片 RecipeCard

> **归属：B 主导定义，C 共审。** 改动需走 PR。
> **状态：READY_FOR_REVIEW。** B 已完成字段口径和真实菜谱示例，待 C review 后升为 FROZEN。
> 本文件在冻结前 **不得被 `solver/` 或 `verify/` import**，否则会出现"字段还在变、下游已经写死"的返工。

---

## 1. 这份契约解决什么问题

求解器和校验器都需要一个统一的"菜谱"表示。原始 CSV 只有 4 列（名称 / 食材清单 / 烹饪步骤 / label），
而**标签体系里根本没有荤素、冷热、烹饪方式、菜品角色这四个维度**（实测：凉菜 0 条、炒炖拌焯 0 条）。

所以 `RecipeCard` 是**重建后**的结构化表示，不是 CSV 行的直接映射。

---

## 2. 必填字段（骨架，B 需逐项确认口径）

| 字段 | 类型 | 来源 | 口径 / 实测依据 |
|---|---|---|---|
| `dish_id` | str | 生成 | 稳定主键，建议 `r{行号:04d}` |
| `name` | str | CSV `名称` | 原样保留。**重名 75 个**，多样性惩罚按 `name` 去重 |
| `ingredients` | list[Ingredient] | CSV `食材清单` | 99.7%（1993/2000）有显式 `主料：`/`A料：` 段，可据此分段 |
| `steps` | list[str] | CSV `烹饪步骤` | 原文 |
| `duration_min` | int \| null | 正则抽取 | 含「N 分钟」的 **1394/2000（69.7%）**，其余为 null |
| `raw_label` | list[str] | CSV `label` | **211 条缺失（10.55%）**，须容忍空 |
| `meat_veg` | enum | **重建** | `荤` / `素` / `不确定`。⚠️ 必须扣除调味料白名单（鸡粉/鸡精/蒸鱼豉油/鱼露/蟹味菇） |
| `temp` | enum | **重建** | `冷` / `热` / `不确定`。实测 196 / 1613 / 191 |
| `cook_method` | list[enum] | **重建** | ⚠️ 必须用词边界模式，**显式排除「搅拌」**（污染率 54%） |
| `role` | enum | **重建** | 主食 / 汤羹 / 甜点 / 凉菜 / 热菜 / 其他。名称法只能识别 **11 条凉菜**，须靠步骤特征反推 |
| `allergens` | list[str] | **重建** | 归一 + 上位展开后的过敏原，是硬约束过滤的唯一依据 |
| `nutrition_tendency` | dict[str, int] | **重建** | 六维倾向分（钠/糖/嘌呤/脂/纤维/蛋白），取值 −2..+2。**不做精确营养核算**（官方口径） |
| `retrieval_score` | float | 检索时附加 | 本次请求的相关度，默认 0；不写回菜谱库。求解器计入评分，同分保留检索顺序 |

---

角色口径：普通热菜由 B 标记为 `热菜`；`其他` 仅表示无法判定，不自动等同于 `热菜`。C 不负责从名称、步骤推断角色。D 的 `role_plan`、`PlanSlot.role` 与候选卡片使用同一值域，换菜按角色精确匹配。

## 3. 真实菜谱卡片示例

以下示例直接取自 `data/raw/recipes_sample_2000.csv` 第 1 条菜谱“秋梨膏”，不是人工编造。

```json
{
  "dish_id": "r0001",
  "name": "秋梨膏",
  "ingredients": [
    {"segment": "主料", "name": "梨肉", "normalized": "梨肉", "amount": 1000, "amount_text": "1000g"},
    {"segment": null, "name": "红枣肉", "normalized": "红枣肉", "amount": 20, "amount_text": "20g"},
    {"segment": null, "name": "冰糖", "normalized": "冰糖", "amount": 30, "amount_text": "30g"},
    {"segment": null, "name": "罗汉果", "normalized": "罗汉果", "amount": 1, "amount_text": "1个"},
    {"segment": null, "name": "川贝粉", "normalized": "川贝粉", "amount": 10, "amount_text": "10g"},
    {"segment": null, "name": "姜丝", "normalized": "姜", "amount": 25, "amount_text": "25g"}
  ],
  "duration_min": 80,
  "raw_label": ["下午茶", "晚餐", "地方风味", "甜", "儿童", "老人", "助眠"],
  "meat_veg": "素",
  "temp": "冷",
  "cook_method": ["熬煮"],
  "role": "甜点",
  "allergens": [],
  "nutrition_tendency": {
    "钠": null,
    "糖": null,
    "嘌呤": null,
    "脂": null,
    "纤维": null,
    "蛋白": null
  }
}
```

说明：
- `姜丝` 经 `ingredient_dict.json` 归一为 `姜`。
- 主动烹饪时间按 10 + 30 + 10 + 30 = 80 分钟计算；冷藏 2 小时不计入。
- 营养倾向规则尚未冻结，未覆盖字段暂用 `null`。

---

## 4. 待确认（B 填写）

- [ ] `meat_veg` 的「调味料白名单」最终词表（当前候选：鸡粉、鸡精、鸡汁、鸡高汤、蒸鱼豉油、蚝油、鱼露、鱼香、蟹味菇、鱼豆腐、牛油果、鱼子、蛋黄酱、沙拉酱、虾皮）
- [ ] `role` 的判定优先级（名称法 vs 步骤法冲突时谁赢）
- [ ] `nutrition_tendency` 六维的判分规则（由什么信号映射到 −2..+2）
- [ ] `allergens` 上位展开表是否复用 `data/lexicons/allergen_expansion.json`
