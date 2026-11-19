# deploy/ —— 部署与验收（A / 集成负责人）

把 R5 / R6 两次真实部署的经验落进仓库。**在这之前，这些步骤只存在于 A 的本机笔记里**
（`.workbuddy/` 已被 `.gitignore` 忽略），队友和评委都看不到，重装一次就要重新踩坑。

## 目录

| 文件 | 作用 |
|---|---|
| `install.sh` | 一键部署：校验包 → 停服 → 唯一名备份 → 解压 → 切换 → 起服 → 自检。支持 `--dry-run` |
| `rollback.sh` | 回滚到指定备份。**服务健康时默认拒绝执行**（见下） |
| `meal-agent.service` | systemd 单元**参考件**（按线上复刻，不是权威来源；默认不安装） |
| `verify_public.py` | 零依赖公网体检 **17 项**（含 `profile_id` 档案项） |
| `bench/bench_ttft.py` | 并发 + 首 token 压测（P50/P95） |

## 部署三步

```bash
# ① 在本机（Windows / 你的电脑）打包并上传 —— scp 一定要在本机跑，不是在服务器上！
git archive --format=tar.gz -o /tmp/meal-agent-r7.tar.gz HEAD
sha256sum /tmp/meal-agent-r7.tar.gz          # 记下这个值
scp /tmp/meal-agent-r7.tar.gz ubuntu@43.132.213.177:/tmp/

# ② 在服务器上部署（先 --dry-run 跑一遍看要做什么）
sudo bash deploy/install.sh --package /tmp/meal-agent-r7.tar.gz \
                           --sha256 <上一步的值> --dry-run
sudo bash deploy/install.sh --package /tmp/meal-agent-r7.tar.gz --sha256 <上一步的值>

# ③ 公网验收（必做，别只看脚本输出）
python3 deploy/verify_public.py http://43.132.213.177:8000
```

## 回滚

```bash
sudo bash deploy/rollback.sh --list                    # 先看有哪些备份、各自什么版本
sudo bash deploy/rollback.sh --to /opt/meal-agent-bak-1007-120000
```

**服务健康时脚本会拒绝回滚**，要绕过得加 `--force`。这不是多此一举：
R5 上线当天发生过「服务其实是好的，被误执行了回滚」，线上从 R5 退回 R4，
而公网体检依然"能跑"——因为当时的体检**不测 `profile_id`**。
回滚前请先看 `systemctl status`、`tail -a -n 50 /var/log/meal-agent/mock.log`、
以及 `verify_public.py` 的输出，三条都指向"新版有问题"再动手。

## 判断线上到底是哪个版本

```bash
grep -c "alias.get"  /opt/meal-agent/verify/hard_filter.py   # 0=早期版本 / 3=R5 及以后
grep -c "_role_rank" /opt/meal-agent/retrieval/pool.py       # 0=无 R6 修复 / 2=含 R6
systemctl show -p ActiveEnterTimestamp meal-agent-mock       # 服务到底什么时候起的
```

`install.sh` 会在升级前后各打一次这两个标记——**对不上就是没升级成功**。

## 已知坑（都已在脚本里处理）

| 坑 | 表现 | 处理方式 |
|---|---|---|
| 漏 `scp` 上传 | `tar: Cannot open: No such file or directory`，`set -e` 让整段**静默退出**（看着像在跑） | 第 ① 步就 `ls -l` + `sha256sum -c` 前置校验 |
| 同一组命令执行两遍 | `mv` 把 `/opt/meal-agent` 嵌套进备份目录 → `/opt/meal-agent` 消失 | 脚本是一条线性流程，请整段只跑一次；要试跑用 `--dry-run` |
| 用通配符切换 | `mv /opt/meal-agent-new-* /opt/meal-agent` 匹配到 ≥2 个目录时报 `target ... is not a directory` | 用同一次执行里算出的 `$NEW` 变量，永不通配 |
| 服务健康却回滚 | 线上跑旧代码，验收"看起来正常" | `rollback.sh` 默认拒绝，要 `--force` |
| 备份目录属主是 root | 服务以 `ubuntu` 跑，`sessions.db` 打不开 → 只记 WARNING 并**降级纯内存**（不崩，但重启丢会话） | 安装后 `chown -R ubuntu:ubuntu`，并把落盘点放到 `/var/lib/meal-agent/` |
| 日志 grep 报 `binary file matches` | 8000 端口被公网扫描，日志里混进 TLS 原始字节 | `grep -a` |

## sessions.db 放哪

默认会落在 `<仓库根>/sessions.db`。如果 `/opt/meal-agent` 是 `sudo` 解压出来的，
属主是 `root`，而服务以 `ubuntu` 运行 → sqlite 打不开 → **自动降级为纯内存**。
降级不崩（红线③守住了），但重启丢会话、日志也不干净。

`meal-agent.service` 里已经用环境变量 `MEAL_AGENT_SESSION_DB=/var/lib/meal-agent/sessions.db`
固定了落盘点（变量名见 `dialog/session.py`）。安装后记得：

```bash
sudo mkdir -p /var/lib/meal-agent /var/log/meal-agent
sudo chown -R ubuntu:ubuntu /var/lib/meal-agent /var/log/meal-agent
```

⚠️ 这是**惰性建库**：`api/pipeline` 的 `_get_store()` 在**第一条聊天请求**时才建库，
所以刚起服时看不到 `sessions.db` 是正常的，不代表配置错了。

## ⚠️ 未验证事项（请务必自己跑一遍）

- `install.sh` / `rollback.sh` **没有在真实服务器上执行过**（A 的沙箱拦 SSH，
  本机也不是那台服务器）。当前的验证只到 `bash -n` 语法检查 + 逐行 review。
  **请在服务器上先跑 `--dry-run`**，把打印出来的命令看一遍再真跑。
- `meal-agent.service` 是按线上配置复刻的参考件。线上那份可能有本仓库未记录的调整，
  覆盖前先 `systemctl cat meal-agent-mock` 对比。
## Docker 镜像与交付自检

在仓库根目录构建并启动：

```bash
docker build -t meal-agent:local .
docker run --rm -p 127.0.0.1:8000:8000 meal-agent:local
```

镜像包含 API、派生菜谱、词表和用户档案。会话默认写入容器的 `/tmp/meal-agent`。
网页从仓库运行 `python web/serve.py --api http://127.0.0.1:8000`，同源转发 API。
需要接模型时在运行容器时注入 README 中的 `MEAL_AGENT_LLM_*` 环境变量。

服务启动后执行：

```bash
python -m deploy.smoke http://127.0.0.1:8000
python deploy/verify_public.py http://127.0.0.1:8000
python scripts/evaluate_quality.py --browser-cases --url http://127.0.0.1:8000 --stream
```

真实模型联调时加跑 `python -m deploy.smoke http://127.0.0.1:8000 --expect-llm`。
镜像提交前记录 `docker image inspect meal-agent:local --format '{{.Size}}'` 的结果，
并用实际演示环境重复以上自检。
