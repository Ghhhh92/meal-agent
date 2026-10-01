# 契约：HTTP API（OpenAI 兼容层）

> **归属：D 主导定义，A 共审（部署与 CI）。** 改动需走 PR。
> **状态：骨架待填。** D 在 D1 填充路径、字段、错误码并升为 FROZEN。
> 评分是通过这个 API 做的，**它的字段名变了等于全队白干**。

---

## 1. 硬性外部约束（来自赛题口径）

1. **必须公网可 HTTP 访问。** 初赛不交代码不交镜像，但评分靠这个 API。
2. **OpenAI 兼容**，**流式**。
3. 性能按 **首 token + 流式最后一段** 计时；**"系统准备完成后"才开始测**（冷启动不计入）。
4. 会话「**根据会话 ID 来确定**」。

---

## 2. 端点清单（骨架，D 逐项确认）

| 方法 | 路径 | 说明 | 状态 |
|---|---|---|---|
| GET | `/healthz` | 健康检查。**必须最先上线**（A 的 D1 Mock 就用它验证公网连通） | 待实现 |
| POST | `/v1/chat/completions` | 主入口，OpenAI 兼容，`stream: true/false` 均须支持 | 待实现 |
| GET | `/v1/models` | 部分评测客户端会先探测。建议实现，成本极低 | 待确认是否必需 |
| POST | `/session/reset` | 显式清空会话（可选，兜底能力） | 待确认是否必需 |

---

## 3. Session 传递（四条路径，优先级从高到低）

这是上一轮定死的规则，D 必须**全部实现**，其中第 4 条是兜底：

| 优先级 | 来源 | 说明 |
|---|---|---|
| 1 | `body.session_id` | 标准字段，优先 |
| 2 | Header `X-Session-Id` | 兼容只发 header 的客户端 |
| 3 | `body.user` | OpenAI 的 `user` 字段，退而求其次 |
| 4 | **从 `messages` 无状态重建** | ★ 兜底。**必须实现**——评测脚本可能完全不传会话标识 |

> ⚠️ 第 4 条不是"以后再说"。回放固定脚本时若客户端不带任何 session 标识，
> 缺了它系统就是无状态单轮，多轮用例直接全挂。

### 会话响应头编码

`X-Session-Id` 回显当前会话标识，可在后续请求中原样作为同名请求头发送。
普通可打印 ASCII 标识保持原样；含非 ASCII、控制字符或以保留前缀 `utf8:`
开头的标识，使用 `utf8:` 加 UTF-8 百分号编码。服务端只在读取请求头时
解码此格式，`body.session_id`、`body.user` 和非流式 `x_agent.session_id`
仍使用原始业务值。客户端无需自行解码或哈希响应头。

---

## 4. 请求 / 响应示例（骨架，D 填充）

### 4.1 请求

```json
{
  "model": "meal-agent",
  "stream": true,
  "session_id": "case-20",
  "messages": [
    {"role": "user", "content": "我最近在减脂，晚餐想吃点清淡的，两个人吃"}
  ]
}
```

### 4.2 流式响应（`text/event-stream`）

```
data: {"choices":[{"delta":{"role":"assistant"},"index":0}]}

data: {"choices":[{"delta":{"content":"为您安排"},"index":0}]}

data: {"choices":[{"delta":{"content":"……"},"index":0,"finish_reason":null}]}

data: {"choices":[{"delta":{},"index":0,"finish_reason":"stop"}]}

data: [DONE]
```

> **⚠️ 首 token 计时口径（D 与 A 必须用同一套，否则数字没法对）**
>
> 首 token 一律以 **首个 `delta` 里含 `content` 的 chunk** 为准，**首帧空 `role` chunk 不计入**。
>
> 首帧发 `{"delta":{"role":"assistant"}}` 是 OpenAI 的既有行为，本契约保留它；但它只是"开始响应"信号，
> 不是"开始出答案"。**把空 role 帧当首 token 计时等于抢跑**，会直接撞上项目已定的红线
> （不采用空 role chunk 抢 TTFT），专家评审占比很高，不值得冒这个险。
>
> 实测参照（Mock，本机）：**首帧 15ms / 首个 content 帧 96ms**（配置等待 80ms）。
> 两个数要分别记录，只报一个数会被问"到底是哪个"。

### 4.3 非流式响应

```json
{
  "id": "chatcmpl-xxx",
  "object": "chat.completion",
  "created": 1758500000,
  "model": "meal-agent",
  "choices": [
    {"index": 0, "message": {"role": "assistant", "content": "…"}, "finish_reason": "stop"}
  ],
  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
}
```

> `usage` 在本地 vLLM 下可能不准或缺失，**不要让业务逻辑依赖它**。

---

## 5. 错误码与降级契约（D 填充）

**红线：任何失败路径都必须返回可用内容，不许返回裸 5xx。** 0 分来自超时和报错，不来自答案不完美。

| 场景 | HTTP | 行为 |
|---|---|---|
| 检索无结果 | 200 | 走生成层兜底方案，**仍返回完整推荐** |
| LLM 超时 | 200 | 走 `gen/fallback.py` 模板直出（不依赖 LLM） |
| 请求体不合法 | 400 | 返回可读错误信息 + 最小可用示例 |
| 会话不存在 | 200 | 按第 4 条无状态重建，不报错 |
| 内部异常 | 200 | 返回降级方案 + 在日志中记 `trace_id` |

---

## 6. 待确认（D 填写）

- [ ] `/v1/models` 与 `/session/reset` 是否实现
- [ ] `usage` 字段是否必须返回真实值
- [ ] 流式分块粒度（按句 flush / 按 token flush）—— 影响"流式最后一段"的计时
- [ ] 请求体是否接受 `constraints` 扩展字段（还是只从自然语言解析）
- [ ] 错误响应体格式是否遵循 OpenAI 的 `{"error": {...}}` 结构
