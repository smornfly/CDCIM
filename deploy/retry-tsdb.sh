#!/usr/bin/env bash
# ============================================================
# 数据栈恢复（保卷，不动数据）—— tsdb 起来之后的收尾流水线
#
#   bash deploy/retry-tsdb.sh
#
# 背景：2026-11-30 的故障根因是 tsdb 的 nofile=1024 导致 taosd 静默退出，
# 已在 docker-compose.yml 改为 ulimits.nofile=65535，taosd 已正常监听。
#
# 本脚本只做「确认 tsdb 在服务 → 交给 verify.sh 完成剩余一切」。
# 刻意不再自己起容器、不再自己等 readyz —— 原因见下。
#
# 为什么不能先等 readyz：
#   /readyz 用 .env 里的口令查 TDengine，而数据卷重建后 root 口令回到镜像
#   默认值（taosdata），要等 verify.sh 第 5 步的 `ALTER USER` 才同步。
#   所以「先 up -d → 等 readyz」必然 180 s 超时失败（2026-11-30 已踩一次）。
#   正确顺序是：先 verify.sh quick（建库 + 同步口令 + 冒烟），readyz 自然变绿。
#
# 日志：deploy/logs/retry-tsdb-latest.log
# ============================================================
set -Eeuo pipefail

cd "$(dirname "$0")/.."
REPO="$(pwd)"
LOG_DIR="${CDCIM_LOG_DIR:-deploy/logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/retry-tsdb-$(date +%Y%m%d-%H%M%S).log"

exec 3>&1 4>&2
exec > >(tee -a "$LOG") 2>&1
TEE_PID=$!
export CDCIM_LOG_ACTIVE=1

SUMMARY="step=start"
finish_log() {
  local code=$?
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code" >> "$LOG"
  exec 1>&3 2>&4
  wait "$TEE_PID" 2>/dev/null || true
  cp -f "$LOG" "$LOG_DIR/retry-tsdb-latest.log" 2>/dev/null || true
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code"
  printf '[日志] %s\n' "$LOG_DIR/retry-tsdb-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
fail() { printf '\n[FAIL] %s\n' "$1" >&2; SUMMARY="step=failed:$2"; exit 1; }

TD_REST="$(grep -E '^PORT_TDENGINE_REST=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"
TD_REST="${TD_REST:-6041}"
TD_PASS="$(grep -E '^TDENGINE_PASSWORD=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"

# taosd 是否在应答：code=0（口令已同步）与 code=855（口令未同步）都算通。
# 不查端口 —— 这个镜像里没有 ss，只有 netstat，按端口判会误判（已踩过）。
td_answering() {
  local body
  body="$(curl -sS -m 6 -u "root:${TD_PASS}" -d 'SELECT 1' \
          "http://127.0.0.1:${TD_REST}/rest/sql" 2>/dev/null || true)"
  printf '%s' "$body" | grep -qE '"code":(0|855)'
}

step "0 取证：内存与 OOM 痕迹"
docker inspect cdcim-tsdb --format \
  '  restarts={{.RestartCount}} oom={{.State.OOMKilled}} exit={{.State.ExitCode}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' 2>/dev/null || true
printf '  cgroup 内存：max=%s current=%s\n' \
  "$(docker exec cdcim-tsdb sh -c 'cat /sys/fs/cgroup/memory.max 2>/dev/null' 2>/dev/null || echo '?')" \
  "$(docker exec cdcim-tsdb sh -c 'cat /sys/fs/cgroup/memory.current 2>/dev/null' 2>/dev/null || echo '?')"
printf '  memory.events：'
docker exec cdcim-tsdb sh -c 'cat /sys/fs/cgroup/memory.events 2>/dev/null | tr "\n" " "' 2>/dev/null || true
printf '\n'

step "0.5 确认 TDengine 在服务"
if td_answering; then
  printf '  [OK] REST 有应答（口令未同步也属正常，verify.sh 第 5 步会同步）\n'
else
  printf '  未应答，尝试重建 tsdb（保卷）...\n'
  ( cd deploy && docker compose up -d --no-deps --force-recreate tsdb ) || fail "起 tsdb 失败" "up"
  deadline=$(( $(date +%s) + 180 )); ok=0
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if td_answering; then ok=1; break; fi
    sleep 5
  done
  if [ "$ok" -ne 1 ]; then
    printf '  --- 容器状态 ---\n'; docker ps -a --filter name=cdcim-tsdb --format '    {{.Status}}' || true
    printf '  --- 进程 ---\n'
    docker exec cdcim-tsdb sh -c 'ps -ef | grep -E "[t]aosd|[t]aosadapter" || echo "    （无 taosd）"' 2>/dev/null || true
    printf '  --- 日志尾部 ---\n'; docker logs --tail 30 cdcim-tsdb 2>&1 | sed 's/^/    /' || true
    fail "tsdb 重建后仍无应答，先看上面日志（不要再删卷，数据不是病根）" "down"
  fi
  printf '  [OK] REST 已应答\n'
fi

# 建库要在 dnode 上分配 vgroup；dnode 未 ready 时 DDL 必失败（卡 65 s 后
# 报 vnode out of service）。这里先等它 ready，再交给 verify.sh。
# 库与超级表是否已就绪：REST 用 .env 口令能查到 st_metric，就说明
# 口令已同步、initdb 已执行过，quick 可以跳过（它本身幂等，但要 5 分钟）。
stack_initialized() {
  local body
  body="$(curl -sS -m 8 -u "root:${TD_PASS}" -d 'SHOW dcim.stables' \
          "http://127.0.0.1:${TD_REST}/rest/sql" 2>/dev/null || true)"
  printf '%s' "$body" | grep -q '"code":0' && printf '%s' "$body" | grep -q 'st_metric'
}

# SHOW DNODES 必须带口令回退：quick 之后 root 口令已 ALTER 成 .env 取值，
# 无口令连接会 Authentication failure，导致永远判不出 ready（已踩两次）。
dnode_status() {
  local out
  out="$(docker exec cdcim-tsdb taos -h cdcim-tsdb -s "SHOW DNODES" 2>&1 || true)"
  case "$out" in
    *"Authentication failure"*|*"failed to connect"*|"")
      out="$(docker exec cdcim-tsdb taos -h cdcim-tsdb -u root -p"${TD_PASS}" -s "SHOW DNODES" 2>&1 || true)" ;;
  esac
  printf '%s' "$out"
}

step "0.6 等 dnode ready（最长 240 s）"
DNODE_OUT=""
deadline=$(( $(date +%s) + 240 )); d_ok=0
while [ "$(date +%s)" -lt "$deadline" ]; do
  DNODE_OUT="$(dnode_status)"
  if printf '%s' "$DNODE_OUT" | grep -qi 'ready'; then d_ok=1; break; fi
  sleep 5
done
printf '%s' "$DNODE_OUT" | tail -4 | sed 's/^/  /'
if [ "$d_ok" -ne 1 ]; then
  printf '  [诊断] dnode 未 ready。taosd 日志尾部：\n'
  docker logs --tail 40 cdcim-tsdb 2>&1 | sed 's/^/    /' || true
  fail "dnode 240 s 未 ready，CREATE DATABASE 必然失败" "dnode"
fi
printf '  [OK] dnode ready\n' 

step "1 verify.sh quick（库未就绪时才执行）"
if stack_initialized; then
  printf '  [跳过] 库与超级表已就绪、口令已同步（上一轮 quick 已通过）\n'
else
  printf '  库未就绪，执行 quick（约 3~8 分钟：建库、同步口令、冒烟）\n'
  bash deploy/verify.sh quick || fail "verify.sh quick 未通过，见 deploy/logs/verify-latest.log" "quick"
  grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true
fi

step "2 复核 readyz（此时口令已同步，应 ready=true）"
body="$(curl -sS -m 10 http://127.0.0.1:8080/readyz 2>&1 || true)"
printf '  %s\n' "${body:0:200}"
printf '%s' "$body" | grep -q '"ready":true' || {
  printf '  [诊断] api 日志尾部：\n'
  docker logs --tail 30 cdcim-api 2>&1 | sed 's/^/    /' || true
  fail "readyz 未就绪" "readyz"
}

step "3 verify.sh full 300（灌回约 4 万条，约 10 分钟）"
bash deploy/verify.sh full 300 || fail "full 300 未通过（数据已写，判据未过，见 verify 日志）" "full300"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

step "4 收尾"
SUMMARY="step=done"
printf '[OK] 数据栈已恢复。下一步验证 TAG 能力：\n'
printf '     python scripts/probe_tdengine_ddl.py\n'
