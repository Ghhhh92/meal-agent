# meal-agent

> 赛题 **ZX-2026-0301「个性化膳食规划 Agent」** —— 第二届浙江省大学生人工智能竞赛 · 方太人工智能专项赛
> 私有仓库。5 人参赛队。当前阶段：**初赛**（只交 PPT + PDF + 演示视频，不交代码/镜像）。

---

## 一句话说清这个系统

**不是**自主 Agent 循环，而是「**模型负责听懂和说清，规则负责不出错**」的管线：模型只出现在 4 个受限调用点（理解兜底 / 偏好映射 / 补位 / 搭配说明），每次输出都要过程序核对；过滤、组菜和核验全部由规则完成。未配置模型时，全链路纯规则也能出完整答案。

```
自然语言 → 意图路由 → ConstraintStack（约束栈）  ← 规则没听懂的分句由 LLM 兜底，只能追加过敏/忌口/必用
                              ↓
              硬约束过滤（过敏/忌口：硬编码，绝不进 Prompt）
                              ↓
              检索（纯规则多因子打分；无 BM25 / 无向量库 / 无重排）
                              ↓
              求解器（单人打分 / 多人分槽贪心 + 冲突消解）  ← 纯函数
                              ↓
              校验器（硬约束 / 菜谱存在性 / 营养倾向）
                              ↓
              规则菜单 → LLM 搭配说明（只引用方案事实，核对不过就不显示）→ OpenAI 兼容流式输出
```

> 检索这一层没有模型：2000 张菜谱卡全量装内存，按必用食材 / 主蛋白 / 口味与偏好 / 角色配额 / 可用食材逐项打分，超时长扣分（`retrieval/pool.py`，127 行）。同分时按菜品角色破序，避免「今晚吃啥」退化成按 CSV 行序出菜。2000 条规模用不上向量库，也不为此多起一个容器。

三条设计红线（改动需全队确认）：

1. **优先官方菜谱库；库内无解时允许实时生成新菜谱**（官方明确：不扣分、加分），但生成菜必须过同一套硬约束校验。
2. **硬约束在 LLM 之前过滤** —— 过敏/忌口菜绝不进 Prompt（每违反一处扣 5 分）。
3. **任何失败路径都必须有降级输出** —— 0 分来自超时和报错，不来自答案不完美。

---

## 快速开始

```bash
git clone https://github.com/Ghhhh92/meal-agent.git
cd meal-agent

# 0. 先验证文档里的数据层数字（B 的 D1 第一件事）
python data/build/verify_dataset.py \
  --csv      data/raw/recipes_sample_2000.csv \
  --profiles data/raw/profiles_50.json
# 预期：比对结果：一致 66 项 / 不一致 0 项    退出码 0

# 1. 跑测试（W1 起有测试文件后）
pytest -q

# 2. 本机起 Mock API（验证接口形状 + 公网部署前的本机自测）
python api/mock_server.py --host 127.0.0.1 --port 8000
#   Windows 也可直接双击  scripts\run_mock.bat
#   若提示找不到 Python（装了但没进 PATH）：set MEAL_AGENT_PYTHON=C:\path\to\python.exe
# 另开一个终端：
curl -s http://127.0.0.1:8000/healthz
# 预期：ready 为 true，source 为 rule（启用模型时为 rule+llm）
```

`verify_dataset.py` 只用 Python 标准库（3.9+），不需要 `pip install`。`mock_server.py` 的回答走 `api/pipeline`，需要 Python 3.11+ 和 `pip install pydantic`。

### 接入外部模型 API

配置模型后，模型只做四件事，每件都有程序核对，失败时退回规则回复：

| 位置 | 模型做什么 | 程序怎么兜住 |
|---|---|---|
| 约束兜底 `gen/understanding.py` | 规则没听懂的分句（如「孩子碰不得花生」「海鲜我一吃就起疹子」），先由词典找出句中食材，模型逐个标成过敏、忌口、必用或无关 | 只接受句中原样出现的食材；只能追加限制，不能删除；句子带否定时不接受必用；含病情、联系方式的分句不发送 |
| 偏好映射 `gen/preference.py` | 把「想吃软和点的」这类口味短句映射到既有偏好 | 只能选固定选项 |
| 受限补位 `gen/supplement.py` | 库内凑不齐时，从已检查的候选里挑补位菜 | 候选全部预先过硬约束 |
| 搭配说明 `gen/explanation.py` | 根据本桌菜名、做法、冷热、荤素和主料写一两句说明 | 提到方案外的菜或食材、含数字、营养含量、功效或过敏表述的一律丢弃 |

使用 `--recipe-mode catalog-only` 仅推荐库内菜，默认使用 `local`（可补位）。`/healthz` 返回 `recipe_mode`。网页的「成员与营养估算」支持不同份量和本餐目标。可用「两个人吃晚饭，只要一道菜，家里只有大米和红薯」体验红薯米饭估算。

对话接口可选 `nutrition_members` 数组，成员使用 `name`、可选的 `profile_id`、`share`（默认 1）、`max_sodium_mg` 和 `min_protein_g`。省略该数组保留本会话设置，传空数组关闭成员估算设置。成员档案引入的硬约束在本会话中继续生效。估算采用 USDA SR Legacy 2018-04 的参考食材和原菜谱所列重量。

通过 `python scripts/evaluate_quality.py --url http://127.0.0.1:8080 --stream --local-regression` 可重放五组模型版多轮回归。

本地可运行 `python scripts/run_local.py --deepseek` 同时启动网页和 API，并在终端提示时输入密钥。默认网页地址为 `http://127.0.0.1:8080/`。去掉 `--deepseek` 可使用规则模式或已有的环境变量配置。

服务启动前设置以下环境变量，适用于 `python api/mock_server.py` 和 `python -m api.app`。

| 变量 | 用途 |
|---|---|
| `MEAL_AGENT_LLM_BASE_URL` | OpenAI 兼容接口基址，例如 `https://provider.example/v1`。也接受以 `/chat/completions` 结尾的完整地址。 |
| `MEAL_AGENT_LLM_MODEL` | 服务商提供的模型 ID。与接口基址同时配置。 |
| `MEAL_AGENT_LLM_API_KEY` | 通过服务的环境变量或密钥管理注入，作为 Bearer 凭据。无鉴权的本地网关可留空。 |
| `MEAL_AGENT_LLM_TIMEOUT_S` | 从开始调用到放弃等待的秒数，默认 `2.5`。 |

模型搭配说明请求只传当前菜单的候选说明，程序将选中的说明加到规则回复末尾。未配置模型时走规则回复。上游超时、限流、不可用或返回未知选项时，继续返回完整的规则回复。

本地启用模型后，规则无法理解且符合口味偏好格式的短句也可以映射到既有软偏好。该调用只传符合格式的短句，不传整段对话。过敏、忌口等条件仍由规则读取。菜谱库凑不齐时，可以从程序构建并复核过的蔬菜菜谱中补位，页面标注「新拟」并显示配料和做法。

配置完成后可用 `python -m eval.runner --llm real --limit 1` 做短联调。随后用以下请求核对现有流式入口，预期先看到菜单，随后看到「搭配说明」及 `[DONE]`。

```bash
curl -sN http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  --data '{"model":"meal-agent","stream":true,"messages":[{"role":"user","content":"两个人吃晚饭，三菜一汤"}]}'
```

---

## 目录结构

| 路径 | 归属 | 说明 |
|---|---|---|
| `contracts/` | **C + D 双人审** | ★ 契约文件。全队唯一真相源，改一次会让 B/C/D 同时挂 |
| `solver/` | C | ★ 纯函数求解器。`schema.py` / `scoring.py` / `compose.py` / `preferences.py` + `tests/`；**禁止 IO / HTTP / LLM / 数据加载**（⚠️ `preferences.py` 现读 `data/lexicons/efficacy_labels.json`，是尚未消掉的例外） |
| `retrieval/` | B | 规则召回与排序（`pool.py`：多因子打分 → 同分按菜品角色破序）。**无 BM25 / 无向量库 / 无 RRF / 无重排**；**过滤不在这层** |
| `dialog/` | D | 意图路由 / 六类交互 / session / 约束栈套用（`constraint/`：槽位 / 人群 / 冲突）/ 多轮修改（`patch.py`） |
| `api/` | D | OpenAI 兼容层。`app.py`（FastAPI，真实服务）与 `mock_server.py`（标准库外壳，用于公网链路最小验证）共用同一条后端路径 `api/pipeline` + `api/backend`；**接口形状以 `contracts/api.md` 为对照** |
| `gen/` | A + D | 受限模型调用点（理解兜底 / 偏好映射 / 补位 / 搭配说明）+ OpenAI 兼容适配器（`adapters/chat_completions.py`，`base_url` 指向本地 vLLM 或云 API；未配置即全规则出答案） |
| `verify/` | **C + E 双人审** | ★ 硬约束过滤（前置，在线关键路径）+ 生成后校验器。**前置与复查共用同一份匹配实现，禁止各写一份** |
| `eval/` | E | 评测集 / 自动评分复刻器 / 回归流水线 |
| `deploy/` | A | 部署脚本（`install.sh` / `rollback.sh` / systemd unit / 公网自检 `smoke.py`、`verify_public.py`）+ 压测 `bench/`；`Dockerfile` 在仓库根目录 |
| `scripts/` | A | 协作工具（`git-hooks/pre-push`：禁止直推 main 的钩子，随仓库同步；`run_mock.bat`：双击启动本机 Mock） |
| `data/raw/` | 只读 | ★ 原始数据，**任何人不得修改** |
| `data/lexicons/` | B（+ C 共审） | 归一词典（食材归一主表 437 词条 / **过敏原归一 + 上位展开表**） |
| `data/build/` | B | 清洗与核验脚本 |
| `docs/` | E | 设计文档、技术方案、PPT 大纲 |

> **模块归属的判定依据是 `docs/膳食推荐Agent_架构与接口设计_v1.0.md` §3.2.1**，不是这份 README，也不是新手手册。三者冲突时以 §3.2.1 为准。

---

## 协作规则（摘要）

- **分支**：简化 trunk-based。`main` 要求永远可运行；改动走 `feat/` `fix/` `chore/`，合并即删。
- **PR**：至少 1 人 review + CI 绿。碰 `contracts/` / `solver/schema.py` → **C + D 双人 approve**；碰 `verify/` → **C + E 双人 approve**。
- **禁止**直推 `main`；**禁止** `git push --force` 到 `main`。
  **⚠️ 本仓库是 GitHub Free + 私有仓库，开不了分支保护**（官方明文：私有仓库需 Pro）→ 靠仓库内钩子 + 站会抽查兜底。**每人跑一次**：
  `git config core.hooksPath scripts/git-hooks`
  （确认：`git config --get core.hooksPath` 输出 `scripts/git-hooks`。钩子在 `scripts/git-hooks/` 里受版本控制，以后改动 `git pull` 即生效。
  ⚠️ **别用 `git push --dry-run` 自检**——实测 dry-run 不触发钩子，会得到"没拦住"的假象。急推 main 用 `git push --no-verify`，并在群里说明。）
  想升级成机器强制 → 学生包免费拿 Pro（`education.github.com/pack`）。
- **CI 硬红线**：W2 起，任何人提交导致「硬约束违规数」或「菜谱幻觉数」**出现非零增长**，CI 直接拒绝合并。

完整规范见 [`docs/团队协作规范与环境准备_v1.0.md`](docs/团队协作规范与环境准备_v1.0.md)。

---

## 文档索引

> **三份主文档的关系**：架构文档 = **技术真相源**（含 **§3.2.1 模块归属表**，分工问题以它为准）；协作规范 = **机制真相源**；新手手册 = **执行视图（派生）**。

| 文档 | 内容 |
|---|---|
| **`docs/新手通关手册.md`** | ★★ **第一次参与的人从这里开始**（v1.1）：比赛要交什么 / 系统长什么样 / 五人任务表 / 三周时间线 / 第一天照着敲 / 术语表 / 变更记录 |
| **`docs/D1任务卡.md`** | ★ **每天开工前读**：每人一张卡，含"做到什么算完成"的验收命令 |
| `docs/膳食推荐Agent_架构与接口设计_v1.0.md` | 主干设计：架构 / 数据实况 / 检索 / 多轮交互 / 接口 / harness / 分工排期。**§3.2.1 模块归属表 = 分工的唯一依据** |
| `contracts/constraint_stack.md` | ★ 约束栈 Schema 契约（全队唯一阻塞点） |
| `docs/团队协作规范与环境准备_v1.0.md` | 仓库初始化 / 分支保护真相 / CODEOWNERS / CI 门禁 / 技术选型 |
| `docs/初赛PPT大纲_v1.0.md` | 16 页大纲 + 长文档→PPT 裁剪映射表 |

---

## 数据引用纪律

文档与 PPT 里的每个精确数字分两类，**禁止混用**：

- **实测**（✅ 可复现）——由 `data/build/verify_dataset.py` 从 `data/raw/` 一键算出。引用时说明「实测」并给出脚本路径。
- **设计目标**（❌ 不可复现）——延迟预算、评测集规模、通过线、阈值参数。引用时必须标明是预算/规划值。

复现结论：**66 项全部一致**（2026-09-22）。任何数字改动后必须重跑脚本，退出码非 0 视为文档错误。

---

## 版权

私有仓库，版权归参赛队全体成员。未经全队同意不得公开、复用或分发。
第三方素材（模型权重、数据集、开源库）的许可证见 `docs/团队协作规范与环境准备_v1.0.md` §5–§6；**规避 GPL/AGPL**（决赛需交源码）。
