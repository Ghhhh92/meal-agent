# 契约：HTTP API（OpenAI 兼容层）

> **归属：D 主导定义，A 共审（部署与 CI）。** 改动需走 PR，`/contracts/` 需 C + D 双人 approve。
> **状态：DRAFT v0.9.1（2026-10-01）。** 待 C + D 共审后冻结为 v1.0，此后改字段必须先在群里说。
> 评分是通过这个 API 做的，**它的字段名变了等于全队白干**。
>
> **实现边界**：Mock 与 API 骨架用于接口联调；本文的补丁合并、档案绑定与约束栈重建规则是接入要求，尚不能据此声称已实现。真实服务须保持 OpenAI 兼容的响应形状。
> **来源**：本文由《架构与接口设计 v1.0》的接口设计整理而来；对外 HTTP 行为以本文为准，内部完整约束栈以 `contracts/constraint_stack.md` 为准。

---

## 1. 硬性外部约束（来自赛题口径）

1. **必须公网可 HTTP 访问。** 初赛不交代码不交镜像，但评分靠这个 API。
2. **OpenAI 兼容**，**流式**。
3. 性能按 **首 token + 流式最后一段** 计时；「系统准备完成后」才开始测（冷启动不计入）。
4. 会话「**根据会话 ID 来确定**」。
5. 官方 20 组对话用例（`data/raw/dialogue_cases_20.json`）**只有用户原话**，不带会话 ID、不带档案编号。所以本接口必须能**只靠 `messages` 工作**。

---

## 2. 端点清单

| 方法 | 路径 | 说明 | W1 是否实现 |
|---|---|---|---|
| GET | `/healthz` | 健康检查。返回 `{"status":"ok", ...}` | ✅ 必须 |
| POST | `/v1/chat/completions` | 主入口，`stream: true/false` 均须支持 | ✅ 必须 |
| GET | `/v1/models` | 列出模型。部分 OpenAI 客户端会先探测它 | ✅ 实现（决策 #1） |
| POST | `/session/reset` | 显式清空某个会话 | ⏸ 不在 W1 实现，W2 视需要再加 |

### 2.1 `/healthz`

```json
{"status": "ok", "model": "meal-agent", "ready": true}
```

- `ready`：模型与索引是否加载完成。`false` 时仍返回 HTTP 200，**不要用非 200 表示「没准备好」**，否则部分探活脚本会判成服务挂了。
- 允许附加调试字段（如 `source`、`version`），客户端必须忽略未知字段。

### 2.2 `/v1/models`

```json
{"object": "list", "data": [{"id": "meal-agent", "object": "model", "owned_by": "meal-agent"}]}
```

---

## 3. Session 传递（四条路径，优先级从高到低）

**全部必须实现**，第 4 条是兜底但不是可选项：

| 优先级 | 来源 | 示例 |
|---|---|---|
| 1 | `body.session_id` | `{"session_id": "s-abc123"}` |
| 2 | Header `X-Session-Id` | `X-Session-Id: s-abc123` |
| 3 | `body.user`（OpenAI 标准字段） | `{"user": "u-07"}` |
| 4 | **从 `messages` 无状态重建** | 什么都不传时，从聊天记录推出上下文 |

规则：

- 取到第一个**非空字符串**就停，后面的不再看。
- **响应里一律回带 Header `X-Session-Id`**，值为服务器最终认定的会话 ID（第 4 条时是服务器算出的 ID）。
- 第 4 条的做法：取最近 N 轮（N ≤ 6）用户消息，逐轮跑约束抽取并累加；会话 ID 使用 `system` 消息与首条非空 `user` 消息的哈希，保持同一对话追加消息时 ID 稳定。
- **会话 ID 查不到**（过期、服务重启丢失）或已存约束栈校验失败时，**不报会话 HTTP 错误**，从 `messages` 重建；有显式 ID 时保留该 ID，没有时才生成哈希 ID。
- 重建窗口外的已知硬约束不得因截取最近 N 轮而消失。无有效缓存时，须从请求携带的全部用户历史消息恢复硬约束；请求没有携带的历史无法恢复，不得声称已保留。

### 3.1 会话 ID 来源与约束栈来源

`x_agent.session_source` 只记录会话 ID 的取得路径；`meta.source_mode` 只记录当前约束栈的建立方式。**两者不得直接赋值或按 ID 载体机械映射。**

| 情况 | `x_agent.session_source` | `meta.source_mode` |
|---|---|---|
| 已取得并校验有效会话栈，维护本轮增量 | 按实际 ID 路径填写 | `explicit` |
| 没有有效会话栈，从用户历史消息恢复约束 | 按实际 ID 路径填写；无显式 ID 时为 `rebuilt` | `rebuilt_from_messages` |
| 没有有效会话栈，也未从消息恢复出约束，以有效档案建立基线 | 按实际 ID 路径填写 | `rebuilt_from_profile` |
| 未从消息或档案恢复约束，以默认值和本轮有效结构化补丁建立新栈 | 按实际 ID 路径填写 | `explicit` |

从消息重建并补入档案或请求补丁后，仍记录 `rebuilt_from_messages`；从档案重建后应用补丁，仍记录 `rebuilt_from_profile`。各字段的具体来源另外写入 `provenance`。

### 会话响应头编码

`X-Session-Id` 回显当前会话标识，可在后续请求中原样作为同名请求头发送。
普通可打印 ASCII 标识保持原样；含非 ASCII、控制字符或以保留前缀 `utf8:`
开头的标识，使用 `utf8:` 加 UTF-8 百分号编码。服务端只在读取请求头时
解码此格式，`body.session_id`、`body.user` 和非流式 `x_agent.session_id`
仍使用原始业务值。客户端无需自行解码或哈希响应头。

---

## 4. 请求

### 4.1 字段

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `messages` | array | ✅ | OpenAI 格式，`role` 为 `system` / `user` / `assistant`。**至少一条** |
| `model` | string | 否 | 任意值都接受，不做校验（避免评测脚本传了别的名字就失败） |
| `stream` | bool | 否 | 默认 `false`（与 OpenAI 一致） |
| `session_id` | string | 否 | 见 §3 |
| `user` | string | 否 | 见 §3 |
| `profile_id` | int | 否 | 档案编号 1–50。接入层验证类型、范围和档案存在性；无效时忽略，不报错、不清除已有有效绑定 |
| `nutrition_members` | array | 否 | 本地逐人估算设置。每项需要 `name`，可提供 `profile_id`、正数 `share`（默认 1）、`max_sodium_mg` 和 `min_protein_g`。省略保留会话设置，传空数组清除成员设置。已有硬约束继续生效。 |
| `constraints` | object | 否 | 可选的**业务条件局部补丁**，主要供内部调试；不是完整 `ConstraintStack`。软偏好及可覆盖业务字段优先于本轮自然语言，硬约束遵守只增不减和显式撤销规则 |
| `temperature` / `top_p` / `max_tokens` | number | 否 | 接受但可以忽略，不因取值报错 |

> **主路径永远是自然语言解析。** 评委大概率只发人话，`constraints` 不传时系统必须完整可用。

### 4.2 示例

```json
{
  "model": "meal-agent",
  "stream": true,
  "session_id": "case-20",
  "messages": [
    {"role": "user", "content": "给我想一顿两个人的晚饭。"},
    {"role": "assistant", "content": "……"},
    {"role": "user", "content": "一个人想吃辣，一个人一点辣都不想碰。"}
  ]
}
```

### 4.3 `constraints` 局部补丁

请求只提供想修改的业务字段，不提供会话元信息、档案绑定、方案历史或校验记录。例如：

```json
{
  "messages": [{"role": "user", "content": "两个人吃晚饭，口味清淡一些。"}],
  "constraints": {
    "hard": {"allergens": ["花生"]},
    "soft": {"taste": {"light": 0.8}},
    "structure": {"people": 2, "meal_slot": "晚餐"}
  }
}
```

允许的字段如下，类型、枚举和范围沿用内部约束栈；补丁里的对象允许省略子字段。

| 对象 | 允许调用方提供的子字段 |
|---|---|
| `hard` | `allergens`、`forbidden_ingredients`、`forbidden_tags`、`clinical`、`religious` |
| `soft` | `taste`、`cuisine_pref`、`efficacy`、`texture`、`difficulty_pref`、`novelty_pref` |
| `structure` | `people`、`meal_slot`、`dish_count`、`role_plan`、`service_style`、`meat_veg_ratio`、`cold_hot_ratio`、`method_diversity`、`audience_members`、`formality` |
| `time_budget` | `max_minutes`、`per_dish_max_minutes`、`max_difficulty`、`prep_ahead_ok` |
| `inventory` | `must_use`、`available`、`strict` |
| `shared` | `prefer_shared_ingredients`、`main_protein_hint` |

- `audience_members` 元素只允许 `role` 与 `constraints`，`source_turn` 由服务端填写；其他嵌套业务对象沿用内部定义。字典键须符合其业务值域，例如 `hard.clinical` 只接受约定的营养维度。
- 类型检查必须基于原始 JSON 值并递归覆盖对象、列表和字典中的业务字段，不依赖 Pydantic 自动转换。整数只接受 JSON 整数，拒绝布尔值、字符串及小数，例如 `people=true`、`people="2"`、`people=2.0` 均无效；数值权重接受有限的 JSON 数值，拒绝布尔值和字符串；字符串、布尔值、对象与列表必须与声明类型一致。`extra="forbid"` 只禁止未知字段，不能替代这项类型检查。
- `schema_version`、`meta`、`profile_ref`、`exclusions`、`plan_versions`、`conflicts`、`provenance` 以及各类来源字段、`hard.locked`、`structure.people_source` 均由服务端维护，调用方不得写入。
- 未提供的字段保持已有值；未提供的对象不重置。`constraints: {}`、空子对象及空字典不产生修改。
- 非硬约束的对象、字典按已提供的键合并，标量和列表覆盖对应字段。非硬约束列表的 `[]` 表示清空该列表；删除字典键不在此补丁协议内。
- `audience_members[].constraints` 中的过敏、忌口、临床及宗教限制须由会话层识别、归一化并并入相应 `hard` 字段，记录成员、原始条件和来源；模型保存成员条件字符串不代表已完成硬约束转换。覆盖或清空成员列表及其条件只更新成员描述与软偏好，不能撤销此前已纳入 `hard` 的限制。新的成员硬约束仍按只增不减规则合并；减少它们必须由用户消息中的明确撤销指令定位并授权。
- `null` 只允许用于内部定义可空的业务叶子字段，如 `dish_count`、`difficulty_pref`、`max_minutes`，表示恢复该字段的未指定状态。顶层 `constraints: null`、对象为 `null`、硬约束为 `null` 均是无效补丁。
- 不接收完整约束栈快照，也不把请求补丁直接传给 `ConstraintStack.model_validate()`。未知字段、禁写字段、类型错误、越界值或合并后不满足模型定义均使**整个补丁无效**，不得只应用其中一部分。

**硬约束合并规则：**

1. 过敏原与禁忌列表先归一化、展开，再与档案、历史和本轮自然语言的硬约束取并集；补丁里的 `[]` 不清除任何已有硬约束。
2. `clinical` 按维度保留已有要求，只自动接受同方向加强；`strict_low` 不得自动降为 `low` 或 `normal`，`low` 不得自动降为 `normal`。`high` 与 `low` / `strict_low` 等不同方向的要求不得自动互换。
3. 有效补丁试图放宽硬约束，或与已有硬约束互斥时，保留已有约束，写入 `conflicts` 且 `must_surface=true`，响应正文说明未采用的条件；这是业务冲突，返回 HTTP 200。
4. 无论 `hard.locked` 是否为 true，补丁都不能作为撤销依据。减少硬约束只允许由用户消息中的**明确撤销指令**触发，由会话层定位被撤销项、记录来源后执行；补丁本身不能授权撤销。
5. 硬约束与软偏好冲突时保留硬约束，并说明取舍；不得为得到完整方案而自动牺牲硬约束。

### 4.4 接入层转换顺序

1. 在开始响应或发送首个 SSE 帧前检查补丁格式、允许字段和原始 JSON 类型；无效补丁返回 `400 INVALID_CONSTRAINTS`。
2. 解析会话 ID，读取并验证已有约束栈；不可用时从用户消息和有效档案重建，填写当前 `schema_version` 与完整 `meta`。内部版本失败不得通过只改版本字符串绕过验证。
3. 档案编号只接受 JSON 整数 1–50，不接受布尔值、字符串或小数。未传、无效、越界或档案不存在时忽略；保留已有有效绑定，无绑定时使用 `profile_id=null`、`bound=false`、`fallback_used=true`。成功绑定后才填写 `bound=true`、`fallback_used=false` 和实际字段名；更换档案不得隐式撤销历史硬约束。
4. 会话层抽取本轮自然语言约束、处理显式撤销，再按补丁规则合并业务字段。补丁产生的非默认字段记录当前轮次与 `via=api.constraints`，并补齐服务端管理的来源字段。
5. 合并在临时副本上完成；按当前严格模型和共用业务校验验证后，才交给 solver。补丁校验与合并后的完整栈验证都须在开始响应或发送首个 SSE 帧前完成。因调用方补丁导致的模型校验失败返回 `400 INVALID_CONSTRAINTS`，不得写回本轮状态；原状态或内部构造失败走重建或 HTTP 200 降级。

`api/app.py` 经 `api/pipeline.py` 将请求扩展字段与会话上下文传入会话层；合并和生命周期由会话层负责，solver 只接收已验证的完整约束栈，保持严格模型与现有函数签名。

### 4.5 接入验收场景（待实现验证）

下表是后续接入的验收要求，不代表当前 API 骨架已通过这些用例。

| 输入或状态 | 预期行为 |
|---|---|
| 仅提供 `constraints.hard.allergens=["花生"]` | 补齐元信息，归一化并累加花生约束，得到可被 solver 验证的完整栈 |
| 已有花生过敏，补丁提供 `hard.allergens=[]` | 花生约束保留，空列表不构成撤销 |
| 补丁提供成员条件「花生过敏」「不辣」 | 会话层将条件归一化并纳入相应 `hard` 字段，补齐成员来源后验证完整栈 |
| 已从成员条件确认花生过敏，本轮覆盖成员或提供 `audience_members=[]` | 保留已知花生约束；列表覆盖或清空不构成撤销 |
| 已有低钠要求，补丁提供同维度 `normal` | 保留低钠，记录并说明未采用的放宽要求，返回 200 |
| 用户本轮明确撤销某个忌口，补丁未重新加入该项 | 会话层定位该项，记录显式撤销来源后移除 |
| 补丁提供 `meta`、未知字段、错误类型或越界人数 | 整个补丁拒绝，首帧前返回 400 + `INVALID_CONSTRAINTS`，本轮状态不写回 |
| `people=true` / `people="2"` / `people=2.0`，或 `soft.taste.light="0.8"` | 基于原始 JSON 类型拒绝整个补丁，返回 400 + `INVALID_CONSTRAINTS`，不得自动转换后接受 |
| `constraints=null` / `constraints={}` | 前者返回 `INVALID_CONSTRAINTS`；后者不修改条件 |
| 已绑定档案 3，本轮 `profile_id=999` 或 `true` | 忽略本轮无效编号，保留档案 3 和已知硬约束 |
| 显式 ID 的缓存丢失，第一轮过敏信息位于最近 6 轮之外 | ID 来源保持原载体，栈来源为 `rebuilt_from_messages`；恢复请求中较早的过敏信息 |
| 已存栈版本不匹配 | 拒绝旧栈，重建并验证或安全降级，返回 200，不对外返回会话错误码 |

---

## 5. 响应

### 5.1 流式（`stream: true`，`Content-Type: text/event-stream`）

```
data: {"id":"chatcmpl-xxx","object":"chat.completion.chunk","created":1758500000,"model":"meal-agent","choices":[{"index":0,"delta":{"role":"assistant"}}]}

data: {"id":"chatcmpl-xxx","object":"chat.completion.chunk","created":1758500000,"model":"meal-agent","choices":[{"index":0,"delta":{"content":"为您安排一顿两人晚餐。"}}]}

data: {"id":"chatcmpl-xxx","object":"chat.completion.chunk","created":1758500000,"model":"meal-agent","choices":[{"index":0,"delta":{"content":"主菜是……"}}]}

data: {"id":"chatcmpl-xxx","object":"chat.completion.chunk","created":1758500000,"model":"meal-agent","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

规则：

1. **首块只给 `role`**，不带 `content`。
2. **按句切块**（决策 #3）：遇到 `。！？；\n` 等句末标点就发送一块；一句超过 40 字时强制切出。这样块数少，「流式最后一段」到得更早。
3. **心跳**：生成前的处理（检索、组菜）超过 1.5s 仍未出第一句时，发 SSE 注释行 `: keep-alive`，防止网关断连。
4. **结束**：最后一块 `delta` 为空、`finish_reason: "stop"`，并附带 `x_agent.degraded` 和 `x_agent.recipe_ids`。随后发 `data: [DONE]`。
5. 必带响应头：`Cache-Control: no-cache`、`X-Accel-Buffering: no`（防止反代把流式缓冲成一次性输出）、`X-Session-Id`。

> **⚠️ 首 token 计时口径（D 与 A 必须用同一套，否则数字没法对）**
>
> 首 token 一律以 **首个 `delta` 里含 `content` 的 chunk** 为准，**首帧空 `role` chunk 不计入**。
> 首帧的 `role` 只是「开始响应」信号，不是「开始出答案」。**把空 role 帧当首 token 计时等于抢跑**，
> 会撞上项目已定的红线（不采用空 role chunk 抢 TTFT），专家评审占比很高，不值得冒这个险。
>
> 实测参照（Mock，本机）：**首帧 15ms / 首个 content 帧 96ms**（配置等待 80ms）。两个数要分别记录。

### 5.2 非流式（`stream: false`）

```json
{
  "id": "chatcmpl-xxx",
  "object": "chat.completion",
  "created": 1758500000,
  "model": "meal-agent",
  "choices": [
    {"index": 0, "message": {"role": "assistant", "content": "…"}, "finish_reason": "stop"}
  ],
  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
  "x_agent": {
    "session_id": "s-20260922-0001",
    "session_source": "body.session_id",
    "intent": "constraint_append",
    "plan_version": 2,
    "degraded": false,
    "verify_passed": true,
    "generated_recipes": 0,
    "trace_id": "a1b2c3d4e5f6"
  }
}
```

- **`usage` 恒为 0**（决策 #2）：字段保留以兼容 OpenAI 客户端，**数值不保证准确，任何业务逻辑和评测都不得依赖它**。
- **`x_agent` 是扩展字段**，供调试和 E 的评测使用，客户端会忽略未知字段，不破坏兼容性。W1 可以只填 `session_id` / `session_source` / `degraded` / `trace_id`，其余 W2 补齐。
  - `session_source` 取值：`body.session_id` / `header.X-Session-Id` / `body.user` / `rebuilt`
  - `degraded`：本次是否走了降级（见 §6）
  - `recipe_ids`：按正文菜单顺序排列的菜谱 ID，可用于详情查询。当前未给出菜单时返回空数组。

---

## 6. 错误码与降级

**红线：任何失败路径都必须返回可用内容，不许返回裸 5xx。** 0 分来自超时和报错，不来自答案不完美。

**请求格式错误返回 400，未知路径返回 404，超并发上限返回 429；会话、模型与业务处理失败返回 200 并重建或降级。** 降级也必须遵守已知硬约束；没有可验证的完整方案时，说明无法满足的条件并给出可行调整，不输出未经校验的具体菜品。

| 场景 | HTTP | 行为 |
|---|---|---|
| 请求体不是合法 JSON | 400 | 返回错误信息 + 最小可用示例（见 6.1） |
| `messages` 缺失、为空或不是数组 | 400 | 同上 |
| `constraints` 格式、字段、类型或取值无效 | 400 | `INVALID_CONSTRAINTS`，不应用补丁、不写回本轮状态；流式也在首帧前返回 JSON 错误 |
| 未知路径 | 404 | `{"error": {...}}` |
| 超过并发上限 | 429 | `RATE_LIMITED`，客户端退避重试 |
| 会话 ID 查不到 | **200** | 按 §3 第 4 条从 `messages` 重建（决策 #5） |
| 已存约束栈版本不匹配或内部模型校验失败 | **200** | 拒绝使用旧栈，重建并验证；仍不可用时安全降级，日志记 `trace_id` |
| 无法从 `messages` 抽出任何约束 | **200** | 给一份**带默认值的完整方案** + 修正入口，**不反问、不等回答** |
| `profile_id` 越界 | **200** | 忽略该字段，按对话内容推荐 |
| 检索无结果 | 200 | 走兜底方案，仍返回完整推荐 |
| 约束互相冲突、无法同时满足 | 200 | 明确说明冲突并给出不违反硬约束的可行部分或调整选项，不自动放宽硬约束 |
| LLM 超时 / 模型未就绪 | 200 | `gen/fallback.py` 模板直出（不依赖 LLM），`degraded: true` |
| 内部异常 | 200 | 返回降级方案，日志记 `trace_id` |
| 流式输出**中途**出错 | 200 | 追加一句降级说明，正常发 `finish_reason: "stop"` 和 `[DONE]`，**不发 error 块** |

### 6.1 错误响应体（遵循 OpenAI 结构）

```json
{
  "error": {
    "message": "messages 缺失或为空，至少需要一条消息",
    "type": "invalid_request_error",
    "code": "INVALID_MESSAGES",
    "param": "messages"
  },
  "minimal_example": {
    "model": "meal-agent",
    "stream": true,
    "messages": [{"role": "user", "content": "晚餐想清淡一点，两个人吃"}]
  }
}
```

| code | HTTP | 触发条件 |
|---|---|---|
| `INVALID_JSON` | 400 | 请求体不是合法 JSON 或顶层不是对象 |
| `INVALID_MESSAGES` | 400 | `messages` 缺失、为空或格式不对 |
| `INVALID_CONSTRAINTS` | 400 | 请求补丁不符合允许的结构、字段、类型或范围，或因补丁导致合并后的模型校验失败 |
| `NOT_FOUND` | 404 | 未知路径 |
| `RATE_LIMITED` | 429 | 超并发上限 |

`SESSION_UNRESOLVABLE` 不属于对外 HTTP 错误码。solver 的 `ValidationError` 或内部校验失败由接入层处理，不直接序列化为 HTTP 错误；只有明确归因于调用方无效补丁的失败返回 `INVALID_CONSTRAINTS`。

---

## 7. 已定决策（2026-09-24，D 拍板）

| # | 问题 | 结论 | 理由 |
|---|---|---|---|
| 1 | `/v1/models` 与 `/session/reset` 是否实现 | `/v1/models` **实现**；`/session/reset` W1 **不实现** | 前者部分客户端会先探测，成本极低；后者评测用不到 |
| 2 | `usage` 是否返回真实值 | **恒为 0，不保证准确** | 评分不看它；本地 vLLM 下数值也不可靠 |
| 3 | 流式切块粒度 | **按句切块** | 与架构文档 §7.4 一致；块数少，「流式最后一段」更早到达，直接对应计时口径 |
| 4 | 是否接受 `constraints` 扩展字段 | **可选业务条件局部补丁，主路径仍是自然语言；不能撤销硬约束** | 支持内部调试和 E 的定向用例，保持内部模型严格校验 |
| 5 | 会话无法识别时怎么办 | **返回 200 + 从 `messages` 重建 / 给默认方案**，不返回 400 | 「任何情况不报错」是红线；官方用例本身就不带会话 ID |
| 6 | 错误响应体格式 | **遵循 OpenAI 的 `{"error": {...}}` 结构** | OpenAI 客户端能直接解析，不会因为格式不认识而抛异常 |
| 7 | 无效结构化补丁如何处理（2026-10-01 补充） | **首个 SSE 帧前返回 400 + `INVALID_CONSTRAINTS`，不部分应用** | 避免调用方误以为过敏等条件已生效 |

---

## 8. 架构文档同步记录

2026-10-01 已同步当前架构文档的接口设计与变更记录。下表保留原写法与当前要求，作为变更依据。

| # | 架构文档原写法 | 本契约 | 原因 |
|---|---|---|---|
| 1 | `SESSION_UNRESOLVABLE` → 400 | **删除该错误码**，改为 200 + 重建 / 默认方案 | 决策 #5 |
| 2 | `PROFILE_NOT_FOUND` → 404 | **删除**，越界时忽略 `profile_id`，返回 200 | 同一条红线：能给答案就不报错 |
| 3 | `MODEL_UNAVAILABLE` → 503 | **删除**，改为 200 + 模板降级 | 同上；`gen/fallback.py` 本来就是为这个准备的 |
| 4 | 流式中途失败：发 `finish_reason:"length"` + `object:"error"` 终止块 | 追加降级说明 + 正常 `stop` + `[DONE]` | 评测客户端遇到不认识的 error 块可能直接抛异常，等于报错 |
| 5 | 可选端点 `POST /v1/sessions`、`DELETE /v1/sessions/{id}` | W1 均不实现 | 评测用不到，先不增加维护面 |

---

## 9. 变更记录

| 版本 | 日期 | 变更 |
|---|---|---|
| 骨架 | 2026-09-22 | A 建立骨架 |
| v0.9 DRAFT | 2026-09-24 | D 填充全部字段、错误码与降级规则；定下 §7 六项决策；列出与架构文档的差异（§8） |
| v0.9.1 DRAFT | 2026-10-01 | 定义局部补丁、空值和硬约束保护；区分 ID 来源与栈来源；补齐档案清洗、原子验证和 `INVALID_CONSTRAINTS`；统一内部失败与 HTTP 降级，同步约束栈及架构文档。实现待接入，共审待完成 |
| v0.9.1 DRAFT 修订 | 2026-10-01 | 补齐成员条件归一化与硬约束保护、原始 JSON 类型检查和首帧前完整验证；统一架构降级规则，新增接入验收场景。实现待接入 |
