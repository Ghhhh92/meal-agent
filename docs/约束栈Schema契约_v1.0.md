# 约束栈 Schema 契约 v1.0

> ⚠️ **正式副本为 [`contracts/constraint_stack.md`](../contracts/constraint_stack.md)**（受 CODEOWNERS 保护）。
> 本文件是文档视图，供阅读与评审；两者必须同步，**冲突时以 `contracts/` 为准**。
>
> **这是全队并行开工的唯一阻塞点。**
> 归属：C 主导定义，D 共审。改动需 C + D 双人 approve（CODEOWNERS 保护）。
> 状态：**待冻结**。D1 站会确认后升为 FROZEN，此后任何改动走 PR + 双人 review。

---

## 0. 这份契约解决什么问题

5 个人并行开发时，最容易崩的不是代码写不出来，而是**三个人对"当前用户约束是什么"的理解不一致**。约束栈就是把这个理解固定下来的唯一数据结构：

- **C** 的求解器从它读输入、往里写 conflicts
- **D** 的会话层负责维护它的生命周期
- **B** 的归一词典负责把自然语言灌进它的标准值域
- **E** 的评分器读它判断"系统是否遗漏了约束"

**规则一：任何模块不得私存约束副本。** 只允许持有 `ConstraintStack` 的引用或序列化快照。

---

## 1. 五条设计规则（违反即判定为契约破坏）

| # | 规则 | 为什么 |
|---|---|---|
| R1 | **单一真相源**：所有约束只在这一个结构里 | 多个副本必然漂移 |
| R2 | **硬约束单调递增**：只增不减，除非用户显式撤销（"其实可以放一点"） | 防"第 3 轮忘了第 1 轮的花生过敏" |
| R3 | **软偏好后覆盖前**：同一维度以最新一轮为准 | 用户改主意要生效 |
| R4 | **冲突不静默**：任何互斥必须写进 `conflicts[]` 且 `must_surface=true`，生成层必须说出来 | "需求矛盾"是 30 分里的独立评分项 |
| R5 | **每个字段带来源**：记录该值是第几轮、由哪句话推出 | 评审会问"你怎么知道他不吃辣" |

---

## 2. 顶层结构

```
ConstraintStack
├── schema_version          str     契约版本，所有模块入口必须校验
├── meta                    object  会话元信息
├── profile_ref             object  档案绑定与容错审计
├── hard                    object  ★ 硬约束（过敏 / 忌口 / 临床）
├── soft                    object  软偏好（口味 / 菜系 / 功效 / 口感）
├── structure               object  结构要求（人数 / 餐次 / 槽位 / 荤素比 / 冷热比）
├── time_budget             object  时间与复杂度预算
├── inventory               object  可用食材
├── shared                  object  多人食材共用诉求
├── exclusions              array   负反馈黑名单
├── plan_versions           array   方案版本栈（支持回溯）
├── conflicts               array   冲突记录（必须 surface）
└── provenance              object  字段级来源追踪
```

---

## 3. 字段定义

### 3.1 `meta`

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `session_id` | str | 是 | — | 会话标识 |
| `turn` | int | 是 | 1 | 从 1 递增，每轮 +1 |
| `trace_id` | str | 是 | — | 全链路透传 |
| `source_mode` | enum | 是 | — | `explicit` / `rebuilt_from_messages` / `rebuilt_from_profile`。**标明约束栈是显式维护还是重建的**；重建时整体置信度降级，生成层措辞应更保守 |
| `created_at` | str | 是 | — | ISO8601 |
| `updated_at` | str | 是 | — | ISO8601 |

`meta.source_mode` 表示约束栈的建立方式，不表示 HTTP 会话 ID 的载体。`x_agent.session_source` 另行记录 `body.session_id`、`header.X-Session-Id`、`body.user` 或 `rebuilt`。传入显式 ID 但缓存丢失时，从消息恢复的栈仍使用 `rebuilt_from_messages`；有效档案作为唯一恢复基线时使用 `rebuilt_from_profile`。补入本轮结构化条件不改变重建来源。

### 3.2 `profile_ref`

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `profile_id` | int \| null | 是 | null | 1–50；null 表示未绑定档案 |
| `bound` | bool | 是 | false | 是否成功绑定 |
| `fallback_used` | bool | 是 | true | 无档案时使用通用均衡档案，**生成层必须在回复中声明** |
| `raw_fields_seen` | list[str] | 是 | [] | **实际见到的字段名**（如 `特殊人群`），用于别名容错审计 |

HTTP 请求中的档案编号由接入层先检查 JSON 整数类型、1–50 范围和实际档案存在性，不接受布尔值、字符串或小数。无效编号忽略，不直接传给 `ProfileRef`，也不清除已有有效绑定；没有有效绑定时使用本表的无档案默认值。更换档案不自动撤销此前已知的硬约束。

> **`raw_fields_seen` 为什么必须有**：题目文档写的是"慢性疾病"，实际 JSON 用的是 `特殊人群`。评测集的档案字段名可能与两者都不同。记录原始字段名，才能在一次跑崩时立刻定位是哪个别名没覆盖到。

### 3.3 `hard`（硬约束）—— 防扣分第一优先级

| 字段 | 类型 | 必填 | 默认 | 归一规则 |
|---|---|---|---|---|
| `allergens` | list[str] | 是 | [] | **先归一、再上位展开、最后去重排序**（见 §4）。值域是**原子过敏原标准名** |
| `allergen_source` | list[str] | 是 | [] | 展开前的原始表述，审计用（如 `["海鲜"]`） |
| `forbidden_ingredients` | list[str] | 是 | [] | 来自"不吃 X"，归一为标准食材名 |
| `forbidden_tags` | list[str] | 是 | [] | 禁用标签，如 `spicy`、`alcohol`、`raw` |
| `clinical` | dict[str, enum] | 是 | {} | 键：`sodium` / `sugar` / `purine` / `fat` / `protein` / `fiber`；值：`normal` / `low` / `strict_low` / `high` |
| `clinical_source` | dict[str, str] | 是 | {} | 推导来源，如 `{"sodium":"特殊人群:高血压"}` |
| `religious` | list[str] | 是 | [] | 宗教 / 伦理忌口（预留，当前数据未出现） |
| `locked` | bool | 是 | false | true = 用户显式确认过，**禁止任何自动覆盖** |

### 3.4 `soft`（软偏好）—— 所有维度取值 `-1.0 ~ +1.0`

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `taste` | dict[str, float] | 是 | {} | 维度：`spicy` / `sodium` / `sweet` / `sour` / `oil` / `umami` / `light` |
| `taste_source` | dict[str, str] | 是 | {} | 如 `{"spicy": "-1.0 ← 第2轮'别做辣的'"}` |
| `cuisine_pref` | dict[str, float] | 是 | {} | 菜系倾向，键为标准菜系名 |
| `efficacy` | list[str] | 是 | [] | 归一后的功效诉求，如 `["补气血","暖胃"]` |
| `texture` | list[str] | 是 | [] | 如 `["软烂"]` ← "老人牙口不好" |
| `difficulty_pref` | int \| null | 是 | null | 1–5，越低越简单 |
| `novelty_pref` | float | 是 | 0.0 | -1 保守 … +1 尝新 |

### 3.5 `structure`（结构要求）

菜品角色统一为：`主食` / `汤羹` / `甜点` / `凉菜` / `热菜` / `其他`。`role_plan` 的键、`PlanSlot.role` 与 `RecipeCard.role` 均使用这组标准值；普通热菜标为 `热菜`，`其他` 表示无法判定，不作为热菜别名。`audience_members.role` 是人物称呼，不受此菜品值域限制。

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `people` | int | 是 | 1 | 1–20 |
| `people_source` | enum | 是 | `inferred_default` | `explicit` / `from_phrase`（"一家四口"）/ `inferred_default` |
| `meal_slot` | enum | 是 | `未指定` | `早餐` / `午餐` / `晚餐` / `下午茶` / `夜宵` / `未指定` |
| `dish_count` | int \| null | 是 | null | 总菜品数 |
| `role_plan` | dict[str, int] | 是 | {} | 如 `{"凉菜":1,"热菜":2,"汤羹":1}`；单人单餐可为空 |
| `service_style` | enum | 是 | `家常` | `单人简餐` / `家常` / `便当` / `宴请` |
| `meat_veg_ratio` | object | 是 | `{"target":"3:2","tolerance":1}` | **荤素比**（多人宴请评分项） |
| `cold_hot_ratio` | object | 是 | `{"target":"1:4","tolerance":1}` | **冷热比**（多人宴请评分项） |
| `method_diversity` | object | 是 | `{"min_distinct":2}` | **烹饪方式至少几种**（多人宴请评分项） |
| `audience_members` | list[object] | 是 | [] | **多人场景只按对话提到的填**。见下 |
| `formality` | int | 是 | 3 | 1–5 正式度 |

`audience_members[]` 元素：

```json
{ "role": "老人", "constraints": ["软烂", "易咀嚼"], "source_turn": 1 }
{ "role": "小孩", "constraints": ["不辣"],           "source_turn": 1 }
```

> **注意**：官方 08/10 Q3 明确"多人菜单规划根据对话中提到的就好"，**不提供每人的健康档案**。所以 `audience_members` 只填对话中提到的人物和约束，**不要设计"每人档案"的假设**——那套 per-person 营养基线在当前赛制下没有数据来源。

### 3.6 `time_budget`

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `max_minutes` | int \| null | 是 | null | 总时长上限（"别超过45分钟"） |
| `per_dish_max_minutes` | int \| null | 是 | null | 单菜上限 |
| `max_difficulty` | int \| null | 是 | null | 1–5 |
| `prep_ahead_ok` | bool | 是 | true | 允许提前备料 → 可放宽总时长 |

### 3.7 `inventory` / `shared`

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `inventory.must_use` | list[str] | 是 | [] | 必须用掉（"就剩番茄鸡蛋土豆了"会放宽为偏好） |
| `inventory.available` | list[str] | 是 | [] | 现有食材 |
| `inventory.strict` | bool | 是 | false | true = 只能用这些；false = 优先但可追加 |
| `shared.prefer_shared_ingredients` | bool | 是 | false | "大部分食材能共用" |
| `shared.main_protein_hint` | list[str] | 是 | [] | "主菜可以考虑鱼或者鸡翅" |

### 3.8 `exclusions[]`（负反馈黑名单）

```json
{
  "target": "红烧肉",
  "target_type": "dish_name",
  "scope": "dish",
  "slot_id": "slot-2",
  "reason_raw": "太腻了",
  "reason_code": "too_heavy",
  "turn": 3,
  "expires_at_turn": 5
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `target` | str | 被否定的对象 |
| `target_type` | enum | `dish_name` / `ingredient` / `cuisine` / `slot` |
| `scope` | enum | `dish` / `slot` / `whole_plan` |
| `slot_id` | str \| null | scope 为 slot/dish 时的目标槽位 |
| `reason_raw` | str | 用户原话 |
| `reason_code` | str | 归类码，用于统计和解释生成 |
| `turn` | int | 发生在第几轮 |
| `expires_at_turn` | int \| null | 回退撤销用 |

> **回溯时必须撤销 `turn` 在回退点之后产生的 exclusion。** 否则用户会看到"我明明回到上一版了，怎么那道菜还是没了"——这是"回溯"评分项的直接失分点。

### 3.9 `plan_versions[]`（方案版本栈）

```json
{
  "version": 2,
  "turn": 2,
  "slots": [
    {
      "slot_id": "slot-1",
      "role": "热菜",
      "dish_name": "清蒸鲈鱼",
      "recipe_id": "r-0451",
      "source": "library",
      "content_hash": "a3f9c1e8",
      "servings": 2,
      "reason_codes": ["高蛋白低脂", "符合清淡口味", "规避花生过敏", "主菜蛋白：鱼"]
    }
  ],
  "global_metrics": {
    "meat_veg": "3:2",
    "cold_hot": "1:4",
    "methods": ["蒸", "炖", "拌"],
    "total_minutes": 42
  },
  "superseded_by": 3
}
```

| 字段 | 说明 |
|---|---|
| `source` | `library`（官方库内）/ `generated`（实时生成）。**官方 08/14 明确：库内无解时允许实时生成，不扣分、加分** |
| `content_hash` | **最小修改原则的工程保证**：局部替换时未受影响的槽位直接复用哈希匹配的对象，输出文本中这些菜名逐字不变 |
| `reason_codes` | 推荐理由的**结构化依据**。由求解器产出，LLM 只负责串成句子 → **理由不可能幻觉** |
| `slot_id` | 槽位稳定标识，跨版本不变（替换内容不换 id） |

> **`source="generated"` 的硬性要求**：生成的新菜谱**必须同样通过硬约束校验**。不能因为"是生成的"就跳过过敏检查——那是最容易出现的自欺式漏洞。生成层产出后必须过 `verify/`。

### 3.10 `conflicts[]`

```json
{
  "conflict_id": "c1",
  "kind": "hard_soft",
  "parties": ["hard.forbidden_tags:spicy", "audience_members[1].constraints:不辣"],
  "detected_at_turn": 2,
  "resolution": "explained",
  "resolution_note": "为兼顾两位不吃辣者，本桌未安排辣味菜，另附辣油蘸碟",
  "must_surface": true
}
```

**`kind` 的处置规则（C 必须照做的判定表）：**

| `kind` | 含义 | 处置 |
|---|---|---|
| `hard_hard` | 两条硬约束互斥（如一人过敏花生、一人只能吃花生） | **禁止自动解或自动放宽硬约束**。说明冲突，给出不违反硬约束的可行部分或调整选项，明确让用户裁决 |
| `hard_soft` | 硬约束压制软偏好 | 保留 hard，牺牲 soft，**必须 surface** |
| `soft_soft` | 软偏好之间冲突（要辣 vs 清淡） | 按最新轮次覆盖，并 surface |
| `resource` | 时间/人数导致不可行 | 放宽 soft（最多 3 级），surface 说明放宽了哪一级 |

`resolution` 取值：`explained` / `sacrificed_hard` / `narrowed_scope` / `auto_resolved_latest_wins`

### 3.11 `provenance`

```json
{
  "hard.allergens":   { "turn": 1, "utterance": null,              "via": "profile.过敏食材" },
  "soft.taste.spicy": { "turn": 2, "utterance": "别做辣的，口味清淡一点。", "via": "taste_lexicon" },
  "structure.people": { "turn": 1, "utterance": "晚上两个人吃",     "via": "rule:人数抽取" }
}
```

键为字段路径，值为来源。**评审提问时直接可查。**

---

## 4. 归一化词典（必须外置为数据文件，禁止写死在代码里）

全部放在 `data/lexicons/`，由 B 维护，C 与 E 只读引用。

| 文件 | 作用 | 实测依据 |
|---|---|---|
| `allergen_alias.json` | 同义归一 | 档案里 `蟹`(2) 与 `螃蟹`(1) 并存、`豆类`(1) 与 `豆制品`(2) 并存 |
| `allergen_expansion.json` | 上位展开 | 6 人标 `海鲜` 过敏，不展开就漏过滤 → **直接扣分** |
| `taste_lexicon.json` | 19 种口味表述 → 维度向量 | 实测 19 种写法 |
| `efficacy_lexicon.json` | 30+ 健康需求 → 维度向量 | 实测 30+ 种写法 |
| `clinical_map.json` | 特殊人群 → 临床约束 + 禁忌食材 | `高血压`12 / `高血糖`11 / `高尿酸`7 / `孕妇`7 / `备孕`6 / `哺乳期`5 |
| `metric_thresholds.json` | 体检指标 → 约束等级 | 40/50 人有体检指标 |
| `texture_lexicon.json` | `牙口不好`→`软烂`、`胃口不好`→`清淡易消化` | 用例 id14 |
| `ingredient_dict.json` | 食材归一主表 | 见 §4.3 |

### 4.1 `allergen_alias.json`（同义归一）

```json
{
  "蟹": "螃蟹",
  "豆类": "豆制品",
  "花生米": "花生",
  "鸡子": "鸡蛋"
}
```

### 4.2 `allergen_expansion.json`（上位展开）

```json
{
  "海鲜": ["虾", "螃蟹", "贝类", "鱼", "鱿鱼", "章鱼", "蛤", "牡蛎", "海参", "鲍鱼", "扇贝"],
  "坚果": ["花生", "核桃", "杏仁", "腰果", "榛子", "松子", "开心果", "夏威夷果", "碧根果"],
  "牛奶": ["牛奶", "奶油", "黄油", "奶酪", "芝士", "酸奶", "炼乳", "奶粉"],
  "鸡蛋": ["鸡蛋", "蛋清", "蛋黄", "蛋白", "咸蛋", "皮蛋", "全蛋液"],
  "豆制品": ["豆腐", "豆干", "豆浆", "腐竹", "千张", "油豆腐", "豆皮", "素鸡", "豆芽"],
  "贝类": ["蛤", "牡蛎", "扇贝", "花甲", "蛏子", "青口"]
}
```

**展开算法（必须按此顺序）**：

```
1. 读原始值 → 查 alias 表归一       (蟹 → 螃蟹)
2. 查 expansion 表展开              (海鲜 → [虾, 螃蟹, 贝类, ...])
3. 展开结果递归再查 alias/expansion  (贝类 → [蛤, 牡蛎, ...])，最多 3 层，防环
4. 展开结果去重 + 排序
5. 原始值存入 allergen_source
```

**已知冲突（必须处理）**：`坚果` 展开后包含 `花生`，而档案中 `花生` 与 `坚果` 常同时出现 → 展开后**去重**即可，不是错误。

**过滤时的匹配规则**：候选菜谱的**食材清单（去掉括号内加工说明后）**只要命中 `allergens` 中任一原子名 → **整道菜剔除**。同时必须做调味料复核：`鸡粉`/`鸡精`/`蒸鱼豉油`/`蚝油`/`鱼露` 这类含过敏原字样的复合调味料，须在 `ingredient_dict.json` 中标明**是否含该过敏原**——这是漏过滤的高频来源。

### 4.3 `ingredient_dict.json`（食材归一主表）

**实测数据支撑的工作量估算：**

| 指标 | 实测值 |
|---|---|
| 食材片段总数（归一前） | 17462 |
| 不同食材串（归一前，去前缀去括号） | 8224 |
| 二次归一（去数量/单位/加工说明）后 | **2298** |
| **其中出现 ≥5 次（需人工处理）** | **437** |
| 出现 1 次的长尾 | 1307（靠规则泛化，不逐个处理） |
| 单位分布 | 克 8113 / g 4213 / 无单位 2442 / 毫升 785 / 个 725 / 片 229 / 根 208 / 汤匙 103 / 瓣 96 / 只 87 |
| 含显式 `主料：` 或 `A料：` 段 | **1993 / 2000 = 99.7%** |

> 复现命令：`python data/build/verify_dataset.py`（详见《架构与接口设计 v1.0》附录 C）

**结论：B 的归一工作量是 437 个词条，不是 2298 个**，约 1–2 人日。

**已知归一难点（实测）**：

| 原始串 | 问题 | 归一到 |
|---|---|---|
| `盐2小勺` / `盐3小勺` / `盐1大勺` / `盐1` | 数量单位混进名称 | `盐` |
| `葱花适量` / `葱花` | 后缀混入 | `小葱` |
| `食盐` / `盐` | 同义 | `盐` |
| `清水` / `水` / `开水` / `温水` | 同义但温度有烹饪含义 | `水`（温度另存 `water_temp` 属性） |
| `生抽` / `酱油` / `老抽` / `蒸鱼豉油` | 不同调味料，不可归一 | 各自独立，标注 `soy_sauce_type` |
| `白糖` / `白砂糖` / `细砂糖` / `糖粉` / `绵白糖` | 粒度不同、用途不同 | 归一为 `白糖`，保留 `sugar_form` 属性 |
| `食用油` / `色拉油` / `玉米油` / `橄榄油` / `猪油` | 油脂类型影响营养 | 归一为 `食用油`，保留 `oil_type` 属性 |

`ingredient_dict.json` 单条结构：

```json
{
  "canonical": "小葱",
  "aliases": ["葱花", "葱", "香葱", "细香葱"],
  "category": "蔬菜",
  "is_meat": false,
  "contains_allergens": [],
  "nutrition_ref": { "usda_id": "...", "energy_kcal_100g": 0, "sodium_mg_100g": 0 },
  "default_grams": { "小勺": 3, "大勺": 10, "适量": 5, "少许": 2 }
}
```

> `default_grams` 是**"适量/少许"的量化解法**：实测"适量"出现 315 次、"少许"92 次。给默认克数后，营养估算就能跑，输出区间而非点值。

---

## 5. 多轮交互 → patch 操作集（D 与 C 的接口）

| 意图 | `intent` | patch 语义 |
|---|---|---|
| 约束追加 | `constraint_append` | `hard +=` / `soft` 覆盖 / `structure` 覆盖 |
| 局部替换 | `partial_replace` | 定位 `slot_id` → **仅重跑该槽的检索与打分**，其余槽位哈希复制 |
| 方案否定 | `plan_reject` | `exclusions += {scope: whole_plan}` → 推入新 `plan_versions` |
| 模糊追问 | `clarify` | **不产生 patch**；产生 `pending_question` + **必须同时附带带默认值的完整方案** |
| 需求矛盾 | `conflict_resolve` | `conflicts +=`；按 §3.10 判定表处置 |
| 回溯 | `rollback` | `plan_versions` 回退；**撤销回退点之后产生的 exclusions** |

### 5.1 `clarify` 的硬性约束（最容易做错的一类）

用例 `user_messages` 是**预设固定脚本，不是真人**。评测方按脚本逐条发送。如果你第 1 轮反问"请问几位用餐"，第 2 轮送来的却是脚本里既定的新约束——**反问永远得不到回答**，系统若进入"等待澄清"状态就卡死了。

```
错误：「请问您几位用餐？」
      → 等回答；脚本下一条不是回答 → 状态错乱、多轮崩

正确：「我按 2 人清淡晚餐先安排如下……人数不对请告诉我」
      → 同时给出完整方案 + 留下修正入口；下一轮无论来什么都能接
```

**实现约束**：`clarify` 不允许阻塞流程。它产出的回复必须是一个**完整可用的方案 + 一句可修正的声明**。

---

## 6. 合法状态校验清单

这是**求解器入口的断言**，同时被 E 的评分器复用（**必须是同一份代码，禁止各写一份**）。失败处理是内部行为，对外 HTTP 响应由接入层按 `contracts/api.md` 转换。

| # | 校验项 | 失败处理 |
|---|---|---|
| 1 | `schema_version` 匹配当前版本 | 内部模型拒绝旧栈；接入层重建并验证，失败时返回 HTTP 200 安全降级，不返回 `SESSION_UNRESOLVABLE` HTTP 错误 |
| 2 | `hard.allergens` 已归一 + 已展开，无同义重复 | 触发重新归一 |
| 3 | `structure.people >= 1` | 兜底为 1 |
| 4 | `role_plan` 求和 == `dish_count`（当 `dish_count` 非空） | 以 `role_plan` 为准修正 |
| 5 | 每个 `exclusions[].target` 能在索引或历史方案中定位 | 标记 `stale`，不参与过滤但保留 |
| 6 | `plan_versions` 非空时，最后一项 `version == max(version)` | 拒绝写入，防版本错乱 |
| 7 | **所有 `must_surface=true` 的 conflict 必须出现在生成文本中** | 触发一次局部修复（由 `verify/` 校验，这是"交互自然度"的机器判据） |
| 8 | `provenance` 覆盖所有非默认值字段 | 缺失则记为 `unknown`，不阻断 |

### 6.1 HTTP 补丁与内部完整模型的边界

- 请求 `constraints` 是业务条件局部补丁，不是 `ConstraintStack` 快照。允许字段、空值、覆盖及冲突行为由 API 契约定义；请求不能写入 `meta`、`profile_ref`、历史方案、冲突、来源或 `hard.locked` 等服务端状态。
- 接入层经会话层合并当前栈、有效档案、用户消息与补丁，补齐元信息和来源，归一化后验证完整模型；solver 保持 `extra="forbid"`、必需元信息和字段范围校验，不为适配 HTTP 补丁放松模型。
- 接入层须递归检查补丁的原始 JSON 类型，禁止把布尔值、字符串或小数自动转换为整数；数值权重只接受有限的 JSON 数值，其他字段须符合声明类型。`extra="forbid"` 只禁止未知字段，不能替代类型检查。补丁校验和合并后的完整栈验证均在开始 HTTP 响应或首个 SSE 帧前完成。
- 成员条件中的过敏、忌口、临床及宗教限制由会话层归一化并入相应 `hard` 字段，记录成员、原始条件和来源。`AudienceMember` 只保存条件字符串，不自动转换硬约束；覆盖或清空成员列表及其条件不得移除已知硬约束，减少限制仍须用户明确撤销。
- 硬约束默认只增不减，适用于 `hard.locked=false` 和 `true`。补丁里的空硬约束列表不清除已有项；临床条件只自动接受同方向加强，放宽或反向要求保留原约束并生成必须说明的冲突。
- 只有用户消息中的明确撤销指令可以授权减少硬约束，由会话层定位被撤销项并记录来源。结构化补丁不能作为撤销依据，也不能以优先于自然语言为由移除历史或档案中的硬约束。
- 调用方补丁无效时，在首个 SSE 帧前返回 `400 INVALID_CONSTRAINTS`，不部分应用、不写回本轮状态。有效条件之间的业务冲突返回 HTTP 200 并说明取舍，不视为补丁格式错误。
- 已存栈版本错误、内部构造或校验失败不直接成为 HTTP 错误；不得只改版本字符串后继续使用旧栈。接入层重建并验证，仍失败时返回 HTTP 200 安全降级并记录 `trace_id`，不能输出未经硬约束验证的具体菜品。

---

## 7. 完整示例

### 7.1 端到端示例：多轮 + 多人 + 冲突（对应用例 id=20）

**第 1 轮** 用户：「给我想一顿两个人的晚饭。」

```json
{
  "schema_version": "1.0",
  "meta": { "session_id": "s-20260922-0007", "turn": 1, "trace_id": "t-9f2a11",
            "source_mode": "explicit", "created_at": "2026-09-22T18:30:00+08:00",
            "updated_at": "2026-09-22T18:30:00+08:00" },
  "profile_ref": { "profile_id": 3, "bound": true, "fallback_used": false,
                   "raw_fields_seen": ["性别","年龄","劳动强度","特殊人群","口味偏好","过敏食材","健康需求","体检指标"] },
  "hard": {
    "allergens": ["花生"],
    "allergen_source": ["花生"],
    "forbidden_ingredients": [],
    "forbidden_tags": [],
    "clinical": { "sodium": "strict_low", "sugar": "low" },
    "clinical_source": { "sodium": "特殊人群:高血压", "sugar": "特殊人群:高血糖" },
    "religious": [],
    "locked": false
  },
  "soft": {
    "taste": { "light": 0.8, "sodium": -1.0, "oil": -0.5 },
    "taste_source": { "light": "0.8 ← profile.口味偏好:清淡" },
    "cuisine_pref": {},
    "efficacy": ["降血压", "控糖", "护心"],
    "texture": [],
    "difficulty_pref": null,
    "novelty_pref": 0.0
  },
  "structure": {
    "people": 2, "people_source": "from_phrase", "meal_slot": "晚餐",
    "dish_count": null, "role_plan": {}, "service_style": "家常",
    "meat_veg_ratio": { "target": "3:2", "tolerance": 1 },
    "cold_hot_ratio": { "target": "1:4", "tolerance": 1 },
    "method_diversity": { "min_distinct": 2 },
    "audience_members": [],
    "formality": 2
  },
  "time_budget": { "max_minutes": null, "per_dish_max_minutes": null,
                   "max_difficulty": null, "prep_ahead_ok": true },
  "inventory": { "must_use": [], "available": [], "strict": false },
  "shared": { "prefer_shared_ingredients": false, "main_protein_hint": [] },
  "exclusions": [],
  "plan_versions": [
    { "version": 1, "turn": 1,
      "slots": [
        { "slot_id": "slot-1", "role": "热菜", "dish_name": "清蒸鲈鱼",
          "recipe_id": "r-0451", "source": "library", "content_hash": "a3f9c1e8",
          "servings": 2,
          "reason_codes": ["高蛋白低脂", "低钠", "符合清淡口味", "规避花生过敏"] },
        { "slot_id": "slot-2", "role": "热菜", "dish_name": "蒜蓉西兰花",
          "recipe_id": "r-0777", "source": "library", "content_hash": "b7d2e401",
          "servings": 2,
          "reason_codes": ["高纤维", "低钠", "烹饪方式多样：拌"] }
      ],
      "global_metrics": { "meat_veg": "3:2", "cold_hot": "0:2",
                          "methods": ["蒸", "拌"], "total_minutes": 28 },
      "superseded_by": null }
  ],
  "conflicts": [],
  "provenance": {
    "hard.allergens": { "turn": 1, "utterance": null, "via": "profile.过敏食材" },
    "hard.clinical.sodium": { "turn": 1, "utterance": null, "via": "clinical_map:高血压" },
    "structure.people": { "turn": 1, "utterance": "两个人的晚饭", "via": "rule:人数抽取" },
    "structure.meal_slot": { "turn": 1, "utterance": "晚饭", "via": "rule:餐次抽取" }
  }
}
```

**第 2 轮** 用户：「一个人想吃辣，一个人一点辣都不想碰。」

3.10 判定表 → `kind = hard_soft`（不吃辣是硬约束，想吃辣是软偏好）→ 保留 hard、牺牲 soft、必须 surface：

```json
"hard": {
  "allergens": ["花生"],
  "forbidden_tags": ["spicy"],
  "clinical": { "sodium": "strict_low", "sugar": "low" },
  "locked": false
},
"soft": {
  "taste": { "light": 0.8, "spicy": -1.0, "sodium": -1.0, "oil": -0.5 },
  "taste_source": { "spicy": "-1.0 ← 第2轮'一个人一点辣都不想碰'" }
},
"conflicts": [
  { "conflict_id": "c1", "kind": "hard_soft",
    "parties": ["hard.forbidden_tags:spicy", "第2轮诉求:一个人想吃辣"],
    "detected_at_turn": 2, "resolution": "explained",
    "resolution_note": "为兼顾不吃辣的一方，整桌不做辣味菜，另附辣椒蘸碟供喜辣者添加",
    "must_surface": true }
]
```

> `resolution_note` 会直接成为推荐理由的一部分。这就是"推荐理由解释能力"（专家评审 40%）的得分点——**而且它是求解器算出来的，不是 LLM 编的**。

**第 3 轮** 用户：「最好大部分食材能共用，我不想分开做两套，主菜可以考虑鱼或者鸡翅。」

```json
"shared": { "prefer_shared_ingredients": true, "main_protein_hint": ["鱼", "鸡翅"] }
```

**第 4 轮** 用户：「然后整体别超过45分钟，太麻烦的不行。」

```json
"time_budget": { "max_minutes": 45, "per_dish_max_minutes": null,
                 "max_difficulty": 3, "prep_ahead_ok": true }
```

若算法发现"4 道菜 + 45 分钟"不可行 → 新增 `resource` 冲突：

```json
{ "conflict_id": "c2", "kind": "resource",
  "parties": ["time_budget.max_minutes:45", "structure.dish_count:4"],
  "detected_at_turn": 4, "resolution": "narrowed_scope",
  "resolution_note": "45 分钟内我安排了 3 道菜，其中 1 道可提前备好，总计 41 分钟",
  "must_surface": true }
```

### 7.2 无档案退化示例

```json
"profile_ref": { "profile_id": null, "bound": false, "fallback_used": true, "raw_fields_seen": [] },
"hard": { "allergens": [], "clinical": {} }
```

生成层必须声明：「未识别到健康档案，已按通用均衡膳食推荐；如需个性化请提供档案编号。」

---

## 8. 待确认清单

| # | 待核实项 | 核实方式 |
|---|---|---|
| 1 | `metric_thresholds.json` 的体检指标阈值（血糖/血压/尿酸/血脂） | **必须与现行临床指南核对后定版，禁止凭记忆写**。建议咨询校医院或查阅现行《中国高血压防治指南》《中国2型糖尿病防治指南》 |
| 2 | `clinical_map.json` 中"孕妇/备孕/哺乳期"的禁忌食材清单 | 同上，需专业核对 |
| 3 | 官方菜谱库是否会在决赛扩充（影响 `recipe_id` 稳定性） | 赛题群确认 |
| 4 | 评测方是否传 `profile_id`（还是只靠 messages 推断） | 赛题群确认；两种路径都要支持 |
| 5 | `source="generated"` 的新菜谱是否需要标注来源 | 赛题群确认；倾向在文本中自然说明，便于评测 agent 的信息抽取识别 |
