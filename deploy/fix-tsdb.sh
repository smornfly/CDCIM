#!/usr/bin/env bash
# ============================================================
# TDengine 一键修复与恢复（自诊断 → 自升级处置 → 重建验证）
#
#   bash deploy/fix-tsdb.sh
#
# 一条命令跑完，不需要中途粘贴任何东西。全程日志：
#   deploy/logs/fix-tsdb-latest.log（末尾有 [SUMMARY] 行）
#
# 处置顺序（每步失败即停并留下证据，不做无限重试）：
#   0 快照：容器状态 / 健康检查逐次输出 / OOM 标志 / cgroup 内存事件 / 磁盘
#   1 容器内三类探针：taos CLI（FQDN）、taos CLI（127.0.0.1）、REST
#      —— 用来区分「taosd 真挂了」与「健康检查探针自己不通」
#   2 重建 tsdb 容器（force-recreate，数据卷保留）
#   3 仍不健康 → 打印判定依据后退出（此时问题在资源或镜像，不该继续动数据）
#   4 健康 → 拉起其余容器 → verify.sh quick → verify.sh full 300 灌回数据
# ============================================================
set -Eeuo pipefail

cd "$(dirname "$0")/.."
REPO="$(pwd)"
LOG_DIR="${CDCIM_LOG_DIR:-deploy/logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/fix-tsdb-$(date +%Y%m%d-%H%M%S).log"

exec 3>&1 4>&2
exec > >(tee -a "$LOG") 2>&1
TEE_PID=$!
export CDCIM_LOG_ACTIVE=1

SUMMARY="step=start"
finish_log() {
  local code=$?
  exec 1>&3 2>&4
  wait "$TEE_PID" 2>/dev/null || true
  cp -f "$LOG" "$LOG_DIR/fix-tsdb-latest.log" 2>/dev/null || true
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code"
  printf '[日志] %s\n' "$LOG_DIR/fix-tsdb-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
fail() { printf '\n[FAIL] %s\n' "$1" >&2; SUMMARY="step=failed:$2"; exit 1; }

TD_REST_PORT="$(grep -E '^PORT_TDENGINE_REST=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"
TD_REST_PORT="${TD_REST_PORT:-6041}"
TD_PASS="$(grep -E '^TDENGINE_PASSWORD=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"

health_state() {   # -> healthy | unhealthy | starting | none
  docker inspect cdcim-tsdb --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' 2>/dev/null || echo none
}

wait_health() {    # wait_health <seconds>
  local deadline=$(( $(date +%s) + $1 ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    [ "$(health_state)" = "healthy" ] && return 0
    sleep 5
  done
  return 1
}

step "0 快照"
docker ps -a --filter name=cdcim-tsdb --format '  {{.Names}}  {{.Status}}'
printf '  health=%s\n' "$(health_state)"
printf '  重启/OOM/退出码：'
docker inspect cdcim-tsdb --format \
  'restarts={{.RestartCount}} oom={{.State.OOMKilled}} exit={{.State.ExitCode}}' 2>/dev/null || true
printf '  cgroup 内存事件：'
docker exec cdcim-tsdb sh -c 'cat /sys/fs/cgroup/memory.events 2>/dev/null || cat /sys/fs/cgroup/memory/memory.oom_control 2>/dev/null' 2>/dev/null \
  | tr '\n' ' ' || printf '（读不到）'
printf '\n'
printf '  数据卷：\n'
docker volume ls --format '    {{.Name}}' | grep tdengine || printf '    （无）\n'
printf '  WSL 磁盘：'
df -h / /var/lib/docker 2>/dev/null | tail -1 | sed 's/^/  /' || true

step "1 容器内探针（区分真挂 vs 探针自己不通）"
printf '  1a taos -h cdcim-tsdb -s "SHOW DATABASES"：\n'
docker exec cdcim-tsdb sh -c 'taos -h cdcim-tsdb -s "SHOW DATABASES;"' 2>&1 | head -8 | sed 's/^/     /' || true
printf '  1b taos -h 127.0.0.1 -s "SHOW DATABASES"：\n'
docker exec cdcim-tsdb sh -c 'taos -h 127.0.0.1 -s "SHOW DATABASES;"' 2>&1 | head -8 | sed 's/^/     /' || true
printf '  1c 容器内 REST：\n'
docker exec cdcim-tsdb sh -c "curl -sS -m 10 -u root:$TD_PASS -d 'SHOW DATABASES' http://127.0.0.1:6041/rest/sql 2>&1 | head -c 300" \
  | sed 's/^/     /' || true
printf '\n  1d 容器内进程：\n'
docker exec cdcim-tsdb sh -c 'ps -ef | grep -E "[t]aosd|[t]aosadapter" | wc -l' 2>/dev/null | sed 's/^/     进程数=/'
printf '  1e taosd 是否监听 6030：\n'
docker exec cdcim-tsdb sh -c 'ss -lntp 2>/dev/null | grep -E ":6030|:6041" || netstat -lntp 2>/dev/null | grep -E ":6030|:6041"' 2>/dev/null | sed 's/^/     /' || printf '     （无 ss/netstat）\n'

if [ "$(health_state)" = "healthy" ]; then
  printf '\n[OK] tsdb 已健康，跳过重建。\n'
else
  step "2 重建 tsdb 容器（数据卷保留，--force-recreate）"
  printf '  最近一次健康检查输出：\n'
  docker inspect cdcim-tsdb --format '{{json .State.Health}}' 2>/dev/null | head -c 1200 | sed 's/^/     /'
  printf '\n  重建中...\n'
  ( cd deploy && docker compose up -d --force-recreate --no-deps tsdb ) \
    || fail "重建 tsdb 容器失败（看上面的 compose 输出）" "recreate"
  if ! wait_health 240; then
    printf '\n  [诊断] 重建后 240 s 仍未 healthy。taosd 日志尾部：\n'
    docker logs --tail 50 cdcim-tsdb 2>&1 | sed 's/^/     /' || true
    printf '\n  最终状态：health=%s\n' "$(health_state)"
    fail "tsdb 无法健康启动。判定：空数据卷也起不来 → 问题在镜像/资源/内核，不在数据。不要继续动数据，先看上面 taosd 日志。" "unhealthy"
  fi
  printf '  [OK] 重建后 healthy\n'
fi

step "3 拉起其余容器"
( cd deploy && docker compose up -d ) || fail "拉起其余容器失败" "updeps"
printf '  等待 readyz（最长 180 s）...\n'
deadline=$(( $(date +%s) + 180 ))
while [ "$(date +%s)" -lt "$deadline" ]; do
  if curl -sS -m 5 http://127.0.0.1:8080/readyz 2>/dev/null | grep -q '"ready":true'; then
    curl -sS -m 5 http://127.0.0.1:8080/readyz | sed 's/^/  /'
    break
  fi
  sleep 5
done
curl -sS -m 5 http://127.0.0.1:8080/readyz 2>/dev/null | grep -q '"ready":true' \
  || fail "readyz 未在 180 s 内 ready（看 docker compose ps 与各容器日志）" "notready"

step "4 重建库表并冒烟（verify.sh quick，约 3 分钟）"
bash deploy/verify.sh quick || fail "verify.sh quick 未通过，见 deploy/logs/verify-latest.log" "quick"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

step "5 灌回数据（verify.sh full 300，约 10 分钟）"
bash deploy/verify.sh full 300 || fail "full 300 未通过（数据已写入，看 verify 日志）" "full300"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

step "6 收尾"
SUMMARY="step=done"
printf '[OK] 栈已恢复。建议再跑一次 DDL 探针确认能改标签：\n'
printf '     python scripts/probe_tdengine_ddl.py\n'
