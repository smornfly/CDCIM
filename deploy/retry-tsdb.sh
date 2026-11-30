#!/usr/bin/env bash
# ============================================================
# TDengine 重启验证（不动数据卷）——验证 nofile 修复是否生效
#
#   bash deploy/retry-tsdb.sh
#
# 依据（2026-11-30 诊断）：
#   容器内 ulimit -n = 1024，而 TDengine 默认 maxShellConns=50000。
#   前台手动跑 taosd 能跑满 15 s（退出码 124），但由 entrypoint 拉起时
#   打完配置 dump 就静默退出，6030 不监听、容器仍 Up（假健康）。
#   已在 docker-compose.yml 给 tsdb 加 ulimits.nofile=65535。
#
# 流程：重建 tsdb（保卷）→ 等 6030 + REST 双确认 → 拉起其余 → 等 readyz
#       → verify.sh quick → verify.sh full 300 灌回数据
#
# 日志：deploy/logs/retry-tsdb-latest.log
# ============================================================
set -Eeuo pipefail

cd "$(dirname "$0")/.."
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

TD_PORT="$(grep -E '^PORT_TDENGINE=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"; TD_PORT="${TD_PORT:-6030}"
TD_REST="$(grep -E '^PORT_TDENGINE_REST=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"; TD_REST="${TD_REST:-6041}"
TD_PASS="$(grep -E '^TDENGINE_PASSWORD=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"

port_ok() {
  # 容器镜像里没有 ss，只有 netstat —— 只用 ss 会恒为假，导致「明明起来了却判未就绪」
  docker exec cdcim-tsdb sh -c "ss -lnt 2>/dev/null | grep -q ':${TD_PORT} '" 2>/dev/null \
    || docker exec cdcim-tsdb sh -c "netstat -lnt 2>/dev/null | grep -q ':${TD_PORT} '" 2>/dev/null
}

# taosd 有应答就算通：code=0 是正常，code=855 是口令尚未同步（verify.sh 第 5 步会 ALTER USER），
# 两者都证明 taosd 已经在服务端口上工作。
rest_ok() {
  local body
  body="$(curl -sS -m 5 -u "root:${TD_PASS}" -d 'SELECT 1' "http://127.0.0.1:${TD_REST}/rest/sql" 2>/dev/null || true)"
  printf '%s' "$body" | grep -qE '"code":(0|855)'
}

step "0 tsdb 状态确认（已在服务则不重建）"
if port_ok && rest_ok; then
  printf '  [跳过] tsdb 已在服务，无需重建\n'
else
  ( cd deploy && docker compose up -d --no-deps --force-recreate tsdb ) || fail "重建 tsdb 失败（compose 文件可能写错）" "up"
  sleep 5
fi
printf '  容器内 nofile = '
docker exec cdcim-tsdb sh -c 'ulimit -n' 2>/dev/null || printf '（读不到）\n'

step "1 等 ${TD_PORT} 端口 + REST 应答（最长 240 s）"
deadline=$(( $(date +%s) + 240 )); ok=0
while [ "$(date +%s)" -lt "$deadline" ]; do
  if port_ok && rest_ok; then ok=1; break; fi
  sleep 5
done

if [ "$ok" -ne 1 ]; then
  printf '  [诊断] 未就绪。容器状态与日志：\n'
  docker ps -a --filter name=cdcim-tsdb --format '    {{.Status}}' || true
  printf '  进程：\n'
  docker exec cdcim-tsdb sh -c 'ps -ef | grep -E "[t]aosd|[t]aosadapter" || echo "    （无 taosd）"' 2>/dev/null || true
  printf '  日志前 30 行：\n'
  docker logs cdcim-tsdb 2>&1 | head -30 | sed 's/^/    /' || true
  printf '  日志后 20 行：\n'
  docker logs --tail 20 cdcim-tsdb 2>&1 | sed 's/^/    /' || true
  fail "nofile 修正后 taosd 仍未监听 ${TD_PORT}，看上面日志" "notready"
fi
printf '  [OK] %s 监听中，REST 有应答\n' "$TD_PORT"

step "2 拉起其余容器"
( cd deploy && docker compose up -d ) || fail "拉起其余容器失败" "updeps"

step "3 等 readyz（最长 180 s）"
deadline=$(( $(date +%s) + 180 )); n=0
while [ "$(date +%s)" -lt "$deadline" ]; do
  body="$(curl -sS -m 8 http://127.0.0.1:8080/readyz 2>&1 || true)"
  if printf '%s' "$body" | grep -q '"ready":true'; then printf '  %s\n' "$body"; break; fi
  n=$(( n + 1 ))
  if [ $(( n % 3 )) -eq 0 ]; then printf '  [%s] readyz：%s\n' "$(date +%H:%M:%S)" "${body:0:160}"; fi
  sleep 10
done
curl -sS -m 8 http://127.0.0.1:8080/readyz 2>/dev/null | grep -q '"ready":true' \
  || { docker logs --tail 30 cdcim-api 2>&1 | sed 's/^/    /' || true; fail "readyz 未就绪" "readyz"; }

step "4 重建库表并冒烟（verify.sh quick，约 3 分钟）"
bash deploy/verify.sh quick || fail "verify.sh quick 未通过，见 deploy/logs/verify-latest.log" "quick"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

step "5 灌回数据（verify.sh full 300，约 10 分钟）"
bash deploy/verify.sh full 300 || fail "full 300 未通过（数据已写，判据未过，见 verify 日志）" "full300"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

SUMMARY="step=done"
printf '\n[OK] 栈已恢复。再跑一次 DDL 探针确认能改标签：\n'
printf '     python scripts/probe_tdengine_ddl.py\n'
