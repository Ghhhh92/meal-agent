#!/usr/bin/env bash
# ============================================================================
# meal-agent 一键部署（A / 集成负责人维护）
#
# 这个脚本是 R5 / R6 两次真实部署踩坑后固化下来的。它把三条"看起来没事、
# 实际会出事"的教训写成了代码：
#
#   1) 部署包必须先在本机 scp 上传到服务器，再跑本脚本。
#      漏上传时 tar 会报 `Cannot open: No such file or directory`，而 `set -e`
#      会让整段**静默退出**——线上毫发无伤，但你会以为升级在跑。
#      → 所以本脚本第一步就 ls + sha256sum 前置校验。
#
#   2) 「停服 → 改名腾位 → 解压 → 启动」这组动作**只能执行一次**。
#      重复执行时 mv 会把 /opt/meal-agent 嵌套进备份目录，导致 /opt/meal-agent 消失。
#      → 所以本脚本是**线性一条流程**，请整段只跑一次；要试跑就用 --dry-run。
#
#   3) 切换目标**绝不能用通配符**。`mv /opt/meal-agent-new-* /opt/meal-agent`
#      在匹配到 ≥2 个目录时会报 `target ... is not a directory`，而且失败时机很晚。
#      → 所以本脚本用同一次执行里算出来的 "$NEW" 变量，永不通配。
#
# 用法（在服务器上，用 sudo）：
#
#   sudo bash deploy/install.sh --package /tmp/meal-agent-r7.tar.gz \
#                               --sha256 <期望的 sha256>
#   sudo bash deploy/install.sh --package /tmp/xxx.tar.gz --dry-run   # 只看要做什么
#
# 完整参数见 --help。部署完请务必再跑公网验收：
#
#   python3 deploy/verify_public.py http://<公网IP>:8000
# ============================================================================
set -euo pipefail

APP_DIR="/opt/meal-agent"
STATE_DIR="/var/lib/meal-agent"
LOG_DIR="/var/log/meal-agent"
SERVICE="meal-agent-mock"
# 网页演示服务：代码随包一起换，但进程不重启就会继续跑旧代码
# （R8 部署漏重启，导致页面所有菜卡显示「菜谱库中未找到详情」）
WEB_SERVICE="meal-agent-web"
OWNER="ubuntu:ubuntu"
PORT="8000"
PACKAGE=""
SHA256=""
DRY_RUN=0
INSTALL_UNIT=0
SKIP_HEALTH=0
KEEP_BACKUPS=3

log()  { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
die()  { printf '[%s] [ERROR] %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

# run：所有会产生副作用的命令都经它走，这样 --dry-run 能真的只打印不执行。
run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf '  DRY-RUN > %s\n' "$1"
  else
    bash -c "$1"
  fi
}

usage() {
  cat <<'EOF'
用法: sudo bash deploy/install.sh --package <tar.gz> [选项]

必填:
  --package PATH      部署包路径（tar.gz）。请先在**本机** scp 上传到服务器 /tmp。

常用选项:
  --sha256 HEX        期望的 sha256；给了就强制校验包完整性（强烈建议）
  --port N            服务端口（默认 8000）
  --app-dir PATH      部署目录（默认 /opt/meal-agent）
  --service NAME      systemd 服务名（默认 meal-agent-mock）
  --web-service NAME  网页演示服务名（默认 meal-agent-web；填 none 跳过）
  --owner USER:GROUP  目录属主（默认 ubuntu:ubuntu）
  --install-unit      同时安装 deploy/meal-agent.service 并 daemon-reload
                      （默认**不动** systemd 单元，避免覆盖线上已跑通的服务定义）
  --dry-run           只打印将要执行的命令，不做任何改动
  --skip-health       跳过启动后的本机健康检查（不建议）

部署后验收（必须做）:
  python3 deploy/verify_public.py http://<公网IP>:8000
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --package)      PACKAGE="${2:-}"; shift 2 ;;
    --sha256)       SHA256="${2:-}"; shift 2 ;;
    --port)         PORT="${2:-}"; shift 2 ;;
    --app-dir)      APP_DIR="${2:-}"; shift 2 ;;
    --service)      SERVICE="${2:-}"; shift 2 ;;
    --web-service)  WEB_SERVICE="${2:-}"; shift 2 ;;
    --owner)        OWNER="${2:-}"; shift 2 ;;
    --install-unit) INSTALL_UNIT=1; shift ;;
    --dry-run)      DRY_RUN=1; shift ;;
    --skip-health)  SKIP_HEALTH=1; shift ;;
    -h|--help)      usage; exit 0 ;;
    *)              die "未知参数：$1（用 --help 看用法）" ;;
  esac
done

[ "$(id -u)" = "0" ] || die "需要 root：请用 sudo bash $0 ..."
[ -n "$PACKAGE" ]    || { usage; die "必须用 --package 指定部署包"; }
[ -f "$PACKAGE" ]    || die "找不到部署包：$PACKAGE（漏了 scp 上传？scp 要在你的本机跑）"

log "部署目标：$APP_DIR（服务 $SERVICE，端口 $PORT，属主 $OWNER）"
[ "$DRY_RUN" = 1 ] && log "== DRY-RUN：只打印，不改动任何东西 =="

# ── 1. 包完整性前置校验（红线的第一条）────────────────────────────────────
log "① 校验部署包"
if [ -n "$SHA256" ]; then
  printf '%s  %s\n' "$SHA256" "$PACKAGE" | sha256sum -c - \
    || die "SHA256 不匹配 —— 包在上传过程中损坏或不完整，不要继续"
  log "  sha256 OK"
else
  log "  [WARN] 没给 --sha256，跳过了完整性校验（建议下次带上）"
fi
log "  包大小：$(stat -c '%s bytes' "$PACKAGE")"

log "  包内顶层内容："
# ⚠️ 这里不能用 `| head -n 8`：本脚本开了 `set -o pipefail`，head 读够 8 行就关闭管道，
#    tar 随后写 stdout 会收到 SIGPIPE（退出码 141），pipefail 判定整条管道失败，
#    再叠加 set -e → **脚本在第 ① 步就静默退出**（实测：只打印 8 行就回到提示符，
#    服务完全没动，看起来像"跑完了"）。改用 sed 读完全部输入，不会触发 SIGPIPE。
tar -tzf "$PACKAGE" | sed -n '1,8p' | sed 's/^/    /'

# ── 2. 记录现场（升级前先知道现在是什么版本）─────────────────────────────
log "② 升级前版本标记（以后对不上就是没升级成功）"
_mark() {
  # $1 文件路径  $2 正则  $3 标签
  if [ -f "$1" ]; then
    printf '    %-16s %s\n' "$3" "$(grep -c "$2" "$1" || true)"
  else
    printf '    %-16s %s\n' "$3" "(文件不存在)"
  fi
}
_mark "$APP_DIR/verify/hard_filter.py" "alias.get" "alias.get"
_mark "$APP_DIR/retrieval/pool.py"     "_role_rank" "_role_rank"
if [ -f "$APP_DIR/api/mock_server.py" ]; then
  log "    当前服务：$(systemctl is-active "$SERVICE" 2>/dev/null || echo unknown)"
fi

STAMP="$(date +%m%d-%H%M%S)"
BAK="$APP_DIR-bak-$STAMP"
NEW="$APP_DIR-new-$STAMP"
log "本次备份目录：$BAK"

# ── 3. 可选：装 systemd 单元 ─────────────────────────────────────────────
if [ "$INSTALL_UNIT" = 1 ]; then
  UNIT_SRC="$(cd "$(dirname "$0")" && pwd)/meal-agent.service"
  [ -f "$UNIT_SRC" ] || die "找不到 $UNIT_SRC"
  log "③ 安装 systemd 单元 → /etc/systemd/system/$SERVICE.service"
  log "   [注意] 线上已跑通的单元可能有本仓库未记录的自定义项，建议先"
  log "          systemctl cat $SERVICE 对比再决定是否用 --install-unit"
  run "install -m 644 '$UNIT_SRC' /etc/systemd/system/$SERVICE.service"
  run "systemctl daemon-reload"
else
  log "③ 跳过 systemd 单元安装（要用加 --install-unit）"
fi

# ── 4. 停服 → 备份 → 解压 → 切换（整段只跑一次！）────────────────────────
log "④ 停服"
run "systemctl stop $SERVICE || true"

log "⑤ 备份现有目录 → $BAK"
if [ -d "$APP_DIR" ]; then
  run "mv '$APP_DIR' '$BAK'"
else
  log "   （$APP_DIR 不存在，跳过备份）"
fi

log "⑥ 解压到 $NEW"
if [ -d "$NEW" ] && [ -n "$(ls -A "$NEW" 2>/dev/null || true)" ]; then
  die "$NEW 已存在且非空 —— 说明上次执行没走完。请人工确认后删除它再重跑。"
fi
run "mkdir -p '$NEW'"
run "tar -xzf '$PACKAGE' -C '$NEW'"

log "⑦ 校验解压内容（包不对就停在这里，不动线上）"
for f in api/mock_server.py api/app.py api/pipeline.py verify/hard_filter.py retrieval/pool.py solver/schema.py; do
  if [ "$DRY_RUN" = 1 ]; then
    printf '  DRY-RUN > test -f %s/%s\n' "$NEW" "$f"
  elif [ ! -f "$NEW/$f" ]; then
    die "包内容不完整：缺 $NEW/$f。线上已停服，备份在 $BAK，用 deploy/rollback.sh --to $BAK 回滚。"
  fi
done

log "⑧ 切换 $NEW → $APP_DIR（用 \$NEW 变量，不通配）"
run "mv '$NEW' '$APP_DIR'"

log "⑨ 目录属主 + 状态目录（否则 sessions.db 写不进去，只能降级纯内存）"
run "mkdir -p '$STATE_DIR' '$LOG_DIR'"
run "chown -R '$OWNER' '$APP_DIR' '$STATE_DIR' '$LOG_DIR'"

# ── 5. 起服与自检 ───────────────────────────────────────────────────────
log "⑩ 起服"
run "systemctl start $SERVICE"

if [ "$DRY_RUN" = 0 ] && [ "$SKIP_HEALTH" = 0 ]; then
  sleep 2
  systemctl is-active --quiet "$SERVICE" \
    || die "服务没起来。查：systemctl status $SERVICE; tail -a -n 50 $LOG_DIR/mock.log"
  log "   服务 active"

  HEALTH="http://127.0.0.1:$PORT/healthz"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 8 "$HEALTH" >/dev/null || die "健康检查失败：$HEALTH（备份在 $BAK）"
  else
    python3 - "$HEALTH" <<'PY' || die "健康检查失败（备份见 $BAK）"
import sys, urllib.request
urllib.request.urlopen(sys.argv[1], timeout=8).read()
PY
  fi
  log "   /healthz OK"
fi

# 网页演示服务跟后端是两个 systemd 单元，install.sh 只重启后端。
# 不重启 web，它会把旧代码一直留在内存里（R8 踩过：菜卡详情全部取不到）。
if [ "$WEB_SERVICE" != "none" ] && systemctl cat "$WEB_SERVICE" >/dev/null 2>&1; then
  log "⑩-2 重启网页演示服务 $WEB_SERVICE"
  run "systemctl restart $WEB_SERVICE"
  if [ "$DRY_RUN" = 0 ]; then
    sleep 1
    if systemctl is-active --quiet "$WEB_SERVICE"; then
      log "   $WEB_SERVICE active"
    else
      log "   警告：$WEB_SERVICE 未起来，查 journalctl -u $WEB_SERVICE"
    fi
  fi
else
  log "⑩-2 未安装 $WEB_SERVICE，跳过"
fi

log "⑪ 升级后版本标记（应与包内一致）"
_mark "$APP_DIR/verify/hard_filter.py" "alias.get" "alias.get"
_mark "$APP_DIR/retrieval/pool.py"     "_role_rank" "_role_rank"

# ── 6. 备份轮转：只删最旧的、且只删我们自己命名规则的备份 ─────────────────
if [ "$DRY_RUN" = 0 ]; then
  mapfile -t OLD < <(ls -1dt "${APP_DIR}"-bak-* 2>/dev/null | tail -n "+$((KEEP_BACKUPS + 1))" || true)
  if [ "${#OLD[@]}" -gt 0 ]; then
    log "⑫ 备份轮转：保留最近 $KEEP_BACKUPS 个，以下目录请人工确认后自行删除"
    printf '    %s\n' "${OLD[@]}"
    log "    （本脚本**不自动删除**任何目录——磁盘满时最多是麻烦，删错就是灾难）"
  fi
fi

log "==== 完成 ===="
log "下一步（必做）公网验收：python3 deploy/verify_public.py http://<公网IP>:$PORT"
log "若验证不过要回滚：sudo bash deploy/rollback.sh --list ; sudo bash deploy/rollback.sh --to $BAK"
