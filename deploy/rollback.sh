#!/usr/bin/env bash
# ============================================================================
# meal-agent 回滚（A / 集成负责人维护）
#
# ⚠️ 最重要的纪律：**没崩就别回滚。**
#    R5 部署时就发生过一次"服务其实好的，被误回滚成旧版"的事故——当时
#    `systemctl is-active` 返回 active，但有人执行了手册里的回滚步骤，于是
#    线上从 R5 退回 R4，公网验收看起来"能跑"，实际上临床过滤全失效了。
#    所以本脚本默认**只有在服务确实不健康时才允许回滚**，要绕过必须显式 --force。
#
# 用法：
#   sudo bash deploy/rollback.sh --list
#   sudo bash deploy/rollback.sh --to /opt/meal-agent-bak-1007-120000
#   sudo bash deploy/rollback.sh --to <dir> --force     # 服务还健康也强行回滚（慎用）
#   sudo bash deploy/rollback.sh --to <dir> --dry-run
# ============================================================================
set -euo pipefail

APP_DIR="/opt/meal-agent"
SERVICE="meal-agent-mock"
OWNER="ubuntu:ubuntu"
PORT="8000"
BACKUP=""
FORCE=0
DRY_RUN=0
DO_LIST=0

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
die() { printf '[%s] [ERROR] %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf '  DRY-RUN > %s\n' "$1"
  else
    bash -c "$1"
  fi
}

usage() {
  cat <<'EOF'
用法: sudo bash deploy/rollback.sh --to <备份目录> [选项]

  --to PATH      要回滚到哪个备份目录（用 --list 看有哪些）
  --list         列出所有可用备份及其版本标记
  --force        服务还健康时也执行回滚（**慎用**，见文件头说明）
  --dry-run      只打印将要执行的命令
  --app-dir P    部署目录（默认 /opt/meal-agent）
  --service N    systemd 服务名（默认 meal-agent-mock）
  --owner U:G    目录属主（默认 ubuntu:ubuntu）
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --to)      BACKUP="${2:-}"; shift 2 ;;
    --list)    DO_LIST=1; shift ;;
    --force)   FORCE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --app-dir) APP_DIR="${2:-}"; shift 2 ;;
    --service) SERVICE="${2:-}"; shift 2 ;;
    --owner)   OWNER="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *)         die "未知参数：$1" ;;
  esac
done

[ "$(id -u)" = "0" ] || die "需要 root：请用 sudo bash $0 ..."

list_backups() {
  printf '%-42s %-14s %-10s %-12s %s\n' "备份目录" "建立时间" "alias.get" "_role_rank" "服务文件"
  local found=0
  for d in $(ls -1dt "${APP_DIR}"-bak-* "${APP_DIR}"-failed-* 2>/dev/null || true); do
    found=1
    local a r m
    a="$(grep -c 'alias.get' "$d/verify/hard_filter.py" 2>/dev/null || echo -)"
    r="$(grep -c '_role_rank' "$d/retrieval/pool.py" 2>/dev/null || echo -)"
    [ -f "$d/api/mock_server.py" ] && m="有" || m="缺!"
    printf '%-42s %-14s %-10s %-12s %s\n' \
      "$d" "$(date -r "$d" +%m-%d\ %H:%M)" "$a" "$r" "$m"
  done
  if [ "$found" = 0 ]; then
    echo "（在 ${APP_DIR}-* 下没找到任何备份目录）"
  fi
  echo
  echo "版本标记速查：alias.get  0=早期版本 / 3=R5 及以后"
  echo "              _role_rank  0=无 R6 修复 / 2=含 R6 检索同分次序修复"
}

if [ "$DO_LIST" = 1 ] || [ -z "$BACKUP" ]; then
  log "可用备份："
  list_backups
  [ -z "$BACKUP" ] && { echo; usage; exit 0; }
  exit 0
fi

# ── 前置检查 ────────────────────────────────────────────────────────────
[ -d "$BACKUP" ] || die "备份目录不存在：$BACKUP"
[ -f "$BACKUP/api/mock_server.py" ] \
  || die "$BACKUP 里没有 api/mock_server.py —— 这不是一个完整的部署目录，拒绝回滚"

log "服务当前状态：$(systemctl is-active "$SERVICE" 2>/dev/null || echo unknown)"
if ! systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
  log "服务确实不健康 → 允许回滚"
elif [ "$FORCE" = 1 ]; then
  log "服务是健康的，但指定了 --force → 仍然回滚（请确认你知道自己在做什么）"
else
  cat <<'EOF'
[拒绝] 服务当前是 active 的，默认不允许回滚。

  这是刻意的：R5 有过一次"服务其实好的、却被误回滚成旧版"的事故，
  后果是线上跑着旧代码而验收看起来正常。

  请先确认三件事：
    1) systemctl status <服务>            —— 真的在报错吗？
    2) tail -a -n 50 /var/log/meal-agent/mock.log  —— 有没有 Traceback？
    3) python3 deploy/verify_public.py http://<公网IP>:8000 —— 验收真的不过？

  三条都指向"新版有问题"时，再加 --force 重跑。
EOF
  exit 3
fi

STAMP="$(date +%m%d-%H%M%S)"
FAILED="$APP_DIR-failed-$STAMP"
log "回滚计划：$APP_DIR → $FAILED ；$BACKUP → $APP_DIR"
[ "$DRY_RUN" = 1 ] && log "== DRY-RUN：只打印，不改动任何东西 =="

run "systemctl stop $SERVICE || true"
if [ -d "$APP_DIR" ]; then
  run "mv '$APP_DIR' '$FAILED'"
else
  log "（$APP_DIR 不存在，跳过）"
fi
run "mv '$BACKUP' '$APP_DIR'"
run "chown -R '$OWNER' '$APP_DIR'"
run "systemctl start $SERVICE"

if [ "$DRY_RUN" = 0 ]; then
  sleep 2
  systemctl is-active --quiet "$SERVICE" || die "回滚后服务没起来，看 $FAILED 与日志"
  HEALTH="http://127.0.0.1:$PORT/healthz"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 8 "$HEALTH" >/dev/null || die "回滚后健康检查仍失败：$HEALTH"
  fi
  log "回滚完成，服务 active，/healthz OK"
  log "被替换下来的那版留在：$FAILED（确认没用之后再人工删）"
  log "必做：python3 deploy/verify_public.py http://<公网IP>:$PORT"
fi
