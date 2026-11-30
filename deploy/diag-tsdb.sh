#!/usr/bin/env bash
# ============================================================
# 定位「taosd 启动后静默退出」的原因（一次性，只读，不改配置）
#
#   bash deploy/diag-tsdb.sh
#
# 背景：2026-11-30 22:05 干净数据卷 + force-recreate 之后，进程列表里只有
#   PID 1 /tini -- entrypoint.sh
#   PID 7 /bin/sh entrypoint.sh
#   PID 36 taosadapter
# **taosd 不在**，6030 不监听，而 6041（adapter）在监听且回 code=11。
#   taosd 日志停在 "load from env variables cfg success" + 配置 dump，
#   之后没有任何错误就消失 —— 典型的前台崩溃/被信号杀掉。
#
# 本脚本按「最可能 → 最不可能」逐项取证，任何一项命中就能定性：
#   1 前台手动跑 taosd（15 s），抓退出码：139=段错误、137=被 SIGKILL(内存)、
#     124=还在跑（说明能起来，问题在 entrypoint 环境）、其它=自家报错
#   2 资源限制：nofile / nproc / 内存 cgroup 上限
#   3 数据目录可写性
#   4 宿主内核日志里的 segfault / oom
#   5 镜像与二进制信息（是否动态库缺失）
#
# 输出：deploy/logs/diag-tsdb-latest.log
# ============================================================
set -Eeuo pipefail

cd "$(dirname "$0")/.."
LOG_DIR="${CDCIM_LOG_DIR:-deploy/logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/diag-tsdb-$(date +%Y%m%d-%H%M%S).log"

exec 3>&1 4>&2
exec > >(tee -a "$LOG") 2>&1
TEE_PID=$!

SUMMARY="step=start"
finish_log() {
  local code=$?
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code" >> "$LOG"
  exec 1>&3 2>&4
  wait "$TEE_PID" 2>/dev/null || true
  cp -f "$LOG" "$LOG_DIR/diag-tsdb-latest.log" 2>/dev/null || true
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code"
  printf '[日志] %s\n' "$LOG_DIR/diag-tsdb-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }

step "0 现状"
docker ps -a --filter name=cdcim-tsdb --format '  {{.Status}}' || true
docker exec cdcim-tsdb sh -c 'ps -ef | grep -E "[t]aosd|[t]aosadapter" || echo "  （taosd 不在进程表里）"' 2>/dev/null || true

step "1 前台手动运行 taosd（15 秒，抓退出码）"
printf '  说明：124 = 还在运行（说明能起来）；139 = 段错误；137 = 被 SIGKILL；其它 = 自家报错\n'
set +e
# 容器内是 dash/busybox sh，没有 PIPESTATUS；先重定向到文件再取 $?
docker exec cdcim-tsdb sh -c \
  'cd /root && timeout 15 taosd > /tmp/taosd.out 2>&1; echo "退出码: $?"; tail -40 /tmp/taosd.out' \
  | sed 's/^/  /'
set -e

step "2 资源限制"
printf '  nofile/nproc（容器内）：\n'
docker exec cdcim-tsdb sh -c 'ulimit -n; ulimit -u' 2>/dev/null | sed 's/^/    /' || true
printf '  cgroup 内存上限：\n'
docker exec cdcim-tsdb sh -c 'cat /sys/fs/cgroup/memory.max 2>/dev/null || cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null' 2>/dev/null | sed 's/^/    /' || true
printf '  cgroup 内存事件：\n'
docker exec cdcim-tsdb sh -c 'cat /sys/fs/cgroup/memory.events 2>/dev/null' 2>/dev/null | sed 's/^/    /' || true
printf '  容器内内存使用：\n'
docker exec cdcim-tsdb sh -c 'cat /sys/fs/cgroup/memory.current 2>/dev/null' 2>/dev/null | sed 's/^/    /' || true

step "3 数据目录可写性"
docker exec cdcim-tsdb sh -c 'ls -ld /var/lib/taos; df -h /var/lib/taos | tail -1; touch /var/lib/taos/.wtest && echo "写测试: OK" && rm -f /var/lib/taos/.wtest' 2>&1 | sed 's/^/  /' || true
printf '  目录内容：\n'
docker exec cdcim-tsdb sh -c 'ls -la /var/lib/taos 2>/dev/null | head -12' 2>&1 | sed 's/^/    /' || true

step "4 taos.cfg 与关键配置"
docker exec cdcim-tsdb sh -c 'grep -vE "^\s*#|^\s*$" /etc/taos/taos.cfg 2>/dev/null | head -25' 2>&1 | sed 's/^/  /' || true

step "5 二进制与动态库"
docker exec cdcim-tsdb sh -c 'taosd -V 2>&1 | head -5' 2>&1 | sed 's/^/  /' || true
docker exec cdcim-tsdb sh -c 'ldd $(command -v taosd) 2>&1 | grep -i "not found" || echo "  动态库齐全"' 2>&1 | sed 's/^/  /' || true

step "6 入口脚本逻辑"
docker exec cdcim-tsdb sh -c 'sed -n "1,60p" /usr/bin/entrypoint.sh' 2>&1 | sed 's/^/  /' || true

step "7 宿主内核日志（段错误/内存）"
docker logs --tail 5 cdcim-tsdb 2>&1 | sed 's/^/  /' || true

SUMMARY="step=done"
printf '\n结论要点：\n'
printf '  · 第 1 步退出码 124 → taosd 单体可运行，问题在 entrypoint 或端口占用\n'
printf '  · 第 1 步退出码 139 → 段错误，需换镜像版本或看 ulimit\n'
printf '  · 第 1 步退出码 137 → 被内存杀掉，需提高 tsdb mem_limit\n'
printf '  · 第 1 步有明确报错 → 按报错处置\n'
