# 契约：HTTP API（OpenAI 兼容层）

> **归属：D 主导定义，A 共审（部署与 CI）。** 改动需走 PR，`/contracts/` 需 C + D 双人 approve。
> **状态：DRAFT v0.9（2026-09-24）。** D1 站会核对后升为 FROZEN v1.0，此后改字段必须先在群里说。
> 评分是通过这个 API 做的，**它的字段名变了等于全队白干**。
>
> **参考实现**：`api/mock_server.py`（A 写的 Mock）已按本契约的形状实现。真实服务替换 Mock 时，**对外形状一个字段都不许变**。
> **来源**：本文由《架构与接口设计 v1.0》§7 整理而来；两者不一致处以本文为准，差异见 §8，A 需同步改架构文档。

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
- 第 4 条的做法：取最近 N 轮（N ≤ 6）用户消息，逐轮跑约束抽取并累加；会话 ID 用消息内容的哈希生成，保证「同一段对话 → 同一个 ID」。
- **会话 ID 查不到**（过期、服务重启丢失）时，**不报错**，按第 4 条从 `messages` 重建（决策 #5）。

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
| `profile_id` | int | 否 | 使用 `profiles_50.json` 中的第几份健康档案。越界或无效时**忽略**，不报错 |
| `constraints` | object | 否 | 结构化条件的扩展字段，**主要供内部调试**（决策 #4）。结构见约束栈契约 `contracts/constraint_stack.md`。与自然语言冲突时**以本字段为准** |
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
4. **结束**：最后一块 `delta` 为空、`finish_reason: "stop"`，然后发 `data: [DONE]`。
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

---

## 6. 错误码与降级

**红线：任何失败路径都必须返回可用内容，不许返回裸 5xx。** 0 分来自超时和报错，不来自答案不完美。

**只有「请求本身看不懂」才返回非 200**，其余一律 200 + 降级内容：

| 场景 | HTTP | 行为 |
|---|---|---|
| 请求体不是合法 JSON | 400 | 返回错误信息 + 最小可用示例（见 6.1） |
| `messages` 缺失、为空或不是数组 | 400 | 同上 |
| 未知路径 | 404 | `{"error": {...}}` |
| 超过并发上限 | 429 | `RATE_LIMITED`，客户端退避重试 |
| 会话 ID 查不到 | **200** | 按 §3 第 4 条从 `messages` 重建（决策 #5） |
| 无法从 `messages` 抽出任何约束 | **200** | 给一份**带默认值的完整方案** + 修正入口，**不反问、不等回答** |
| `profile_id` 越界 | **200** | 忽略该字段，按对话内容推荐 |
| 检索无结果 | 200 | 走兜底方案，仍返回完整推荐 |
| 约束互相冲突、无法同时满足 | 200 | 给出**标注了取舍**的方案 |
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
| `NOT_FOUND` | 404 | 未知路径 |
| `RATE_LIMITED` | 429 | 超并发上限 |

---

## 7. 已定决策（2026-09-24，D 拍板）

| # | 问题 | 结论 | 理由 |
|---|---|---|---|
| 1 | `/v1/models` 与 `/session/reset` 是否实现 | `/v1/models` **实现**；`/session/reset` W1 **不实现** | 前者部分客户端会先探测，成本极低；后者评测用不到 |
| 2 | `usage` 是否返回真实值 | **恒为 0，不保证准确** | 评分不看它；本地 vLLM 下数值也不可靠 |
| 3 | 流式切块粒度 | **按句切块** | 与架构文档 §7.4 一致；块数少，「流式最后一段」更早到达，直接对应计时口径 |
| 4 | 是否接受 `constraints` 扩展字段 | **可选接受，主路径仍是自然语言** | 评委大概率只发人话；该字段方便内部调试和 E 的定向用例 |
| 5 | 会话无法识别时怎么办 | **返回 200 + 从 `messages` 重建 / 给默认方案**，不返回 400 | 「任何情况不报错」是红线；官方用例本身就不带会话 ID |
| 6 | 错误响应体格式 | **遵循 OpenAI 的 `{"error": {...}}` 结构** | OpenAI 客户端能直接解析，不会因为格式不认识而抛异常 |

---

## 8. 与《架构与接口设计 v1.0》§7 的差异（A 需同步修改架构文档 + §12 变更记录）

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
