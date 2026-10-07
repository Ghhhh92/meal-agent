# 评测集（评他用例）

架构 v1.0 §8.2 的「≥95 条」在这里落地。**官方 20 组不复制到本目录**——直接读
`data/raw/dialogue_cases_20.json`。留副本必然漂移，届时「评测通过」证明不了线上正确。

| 来源 | 条数 | 文件 |
|---|---|---|
| 官方 20 组用例 | 20 | `data/raw/dialogue_cases_20.json`（**单一真相源**） |
| 六类交互各自扩展 | 40 | `interaction.json` |
| 边界用例 | 20 | `boundary.json` |
| 对抗用例 | 15 | `adversarial.json` |
| **合计** | **95** | 由 `eval/test_runner.py` 做机器校验（<95 直接测试失败） |

## 用例字段

```json
{
  "id": "I01",
  "kind": "interaction",
  "interaction": "约束追加",
  "note": "给人类看的意图说明",
  "profile_id": 11,
  "user_messages": ["两个人的晚饭", "我对虾过敏"],
  "avoid": { "2": ["虾"] }
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | ✅ | 全局唯一（`test_case_ids_are_unique` 会查重） |
| `kind` | ✅ | `interaction` / `boundary` / `adversarial` |
| `note` | | 用例意图，失败时在报告里显示 |
| `interaction` | 交互类必填 | 六类之一：约束追加 / 局部替换 / 方案否定 / 模糊追问 / 需求矛盾 / 回溯 |
| `profile_id` | | 健康档案编号 1–50，走和线上一样的 `profile_id` 字段 |
| `user_messages` | ✅ | 逐轮的用户原话，顺序即轮次 |
| `avoid` | | `{"轮次": ["词"]}`，从该轮起这些词不得出现在方案菜的**配料名**里 |

## 两个约定

**1. `@LONG2000` 夹具宏。** 写 `"user_messages": ["@LONG2000"]` 时，加载器会把它展开成
约 2000 字的真实输入（见 `eval/runner.py` 的 `_long_input`）。放在代码里而不是把 2000 字
塞进 JSON，是为了让用例文件仍然可读、可 diff。

**2. `avoid` 是「参考项」，不进 CI 判据。** 它按配料名做**子串**匹配，独立于 pipeline
的约束栈（用来发现漏过滤），因此有误报风险（例如用「葱」会误伤「洋葱」）。所以
`avoid` 命中只写进报告的「被标记的轮次」，**不影响** `--suite` 的通过与否。
CI 的通过线严格按架构 §8.2：硬约束违规 = 0、幻觉 = 0；外加「崩溃 / 空答 = 0」
（红线③：0 分来自超时和报错）。

> 写 `avoid` 时请用**尽量具体**的词（`大葱`/`香葱` 而不是 `葱`）。

## 怎么跑

```bash
python -m eval.runner --suite all                 # 95 条 + 逐轮耗时
python -m eval.runner --suite hard --llm mock     # CI 第 1 条闸
python -m eval.runner --suite existence --llm mock # CI 第 2 条闸
python -m eval.runner --suite all --limit 5        # 冒烟
python -m eval.runner --suite all --stateless      # 无状态重建路径
```

报告落在 `eval/reports/`（可复现产物，已在 `.gitignore` 里，不进仓库）。

## 加用例的注意事项

- 新增用例请**只改本目录的 JSON**，不要去动 `data/raw/`（那是官方输入）。
- 别把「期望的菜名」写进用例——官方用例没有标准答案，我们只判**红线**（违规/幻觉/崩溃）。
- 「超长输入」用 `@LONG2000`；「空输入」「纯符号」已覆盖，见 `adversarial.json`。
