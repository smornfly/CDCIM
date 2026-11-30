#!/usr/bin/env bash
# ============================================================
# TDengine 一键修复 v2（自诊断 → 干净重建 → 只认 6030 → 灌回数据）
#
#   bash deploy/fix-tsdb.sh
#
# 一条命令跑完，日志：deploy/logs/fix-tsdb-latest.log（末尾有 [SUMMARY]）
#
# v1 的教训：
#   · 判「healthy」不够——健康检查 `taos -h cdcim-tsdb` 会在启动初期侥幸通过，
#     之后 taosd 不再监听 6030，容器仍是 healthy（假健康），而 REST 返回
#     code=11 "Unable to establish connection"（10.3 s 后）。
#   · 所以 v2 的就绪判据改成**端口 + REST 双重确认**：容器内 `ss` 能看到
#     6030 LISTEN，且宿主机 REST 能返回 code=0。
#   · v1 还漏了 taosd 自己的启动日志（只看了尾部），本次全量落盘。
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
  # 先写进日志文件再还原 fd —— v1 先还原 fd，导致 [SUMMARY] 只到终端、日志里没有
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code" >> "$LOG"
  exec 1>&3 2>&4
  wait "$TEE_PID" 2>/dev/null || true
  cp -f "$LOG" "$LOG_DIR/fix-tsdb-latest.log" 2>/dev/null || true
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code"
  printf '[日志] %s\n' "$LOG_DIR/fix-tsdb-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
fail() { printf '\n[FAIL] %s\n' "$1" >&2; SUMMARY="step=failed:$2"; exit 1; }

TD_PORT="$(grep -E '^PORT_TDENGINE=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"
TD_PORT="${TD_PORT:-6030}"
TD_REST="$(grep -E '^PORT_TDENGINE_REST=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"
TD_REST="${TD_REST:-6041}"
TD_PASS="$(grep -E '^TDENGINE_PASSWORD=' deploy/.env 2>/dev/null | cut -d= -f2 || true)"

port_ok() { docker exec cdcim-tsdb sh -c "ss -lnt 2>/dev/null | grep -q ':${TD_PORT} '" 2>/dev/null; }

rest_ok() {
  curl -sS -m 5 -u "root:${TD_PASS}" -d 'SELECT 1' "http://127.0.0.1:${TD_REST}/rest/sql" 2>/dev/null \
    | grep -q '"code":0'
}

wait_td_ready() {
  local deadline=$(( $(date +%s) + $1 ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if port_ok && rest_ok; then return 0; fi
    sleep 5
  done
  return 1
}

dump_forensics() {
  printf '\n  --- 容器与健康 ---\n'
  docker ps -a --filter name=cdcim-tsdb --format '    {{.Status}}' || true
  docker inspect cdcim-tsdb --format \
    '    health={{.State.Health.Status}} streak={{.State.Health.FailingStreak}} restarts={{.RestartCount}} oom={{.State.OOMKilled}} exit={{.State.ExitCode}}' 2>/dev/null || true
  printf '  --- 监听端口 ---\n'
  docker exec cdcim-tsdb sh -c "ss -lnt 2>/dev/null | grep -E ':${TD_PORT}|:${TD_REST}'" 2>/dev/null | sed 's/^/    /' || printf '    （无）\n'
  printf '  --- 进程 ---\n'
  docker exec cdcim-tsdb sh -c 'ps -ef | grep -E "[t]aosd|[t]aosadapter"' 2>/dev/null | sed 's/^/    /' || true
  printf '  --- taosd 启动日志（前 40 行）---\n'
  docker logs cdcim-tsdb 2>&1 | head -40 | sed 's/^/    /' || true
  printf '  --- taosd 日志尾部（后 25 行）---\n'
  docker logs --tail 25 cdcim-tsdb 2>&1 | sed 's/^/    /' || true
}

step "0 现状"
docker ps -a --filter name=cdcim-tsdb --format '  {{.Names}}  {{.Status}}' || true
if port_ok; then printf '  %s 监听：是\n' "$TD_PORT"; else printf '  %s 监听：否\n' "$TD_PORT"; fi
if rest_ok; then printf '  REST SELECT 1：code=0\n'; else printf '  REST SELECT 1：失败\n'; fi

if port_ok && rest_ok; then
  printf '\n[OK] TDengine 正常服务，跳过重建。\n'
else
  step "1 取证（含 taosd 自己的启动日志）"
  dump_forensics

  step "2 干净重建：删卷 + 只起 tsdb"
  VOL="$(docker volume ls --format '{{.Name}}' | grep -E '_tdengine-data$' | head -1 || true)"
  [ -n "$VOL" ] || fail "找不到 tdengine-data 卷" "novol"
  printf '  将删除：%s（数据为可再生的测试数据；10 秒后执行，Ctrl-C 可中止）\n' "$VOL"
  for i in $(seq 10 -1 1); do printf '\r  倒计时 %2d s ' "$i"; sleep 1; done
  printf '\n'
  ( cd deploy && docker compose stop tsdb >/dev/null 2>&1 || true )
  docker rm -f cdcim-tsdb >/dev/null 2>&1 || true
  docker volume rm "$VOL" || fail "删卷失败：$VOL（可能被占用）" "rmvol"
  ( cd deploy && docker compose up -d --no-deps --force-recreate tsdb ) || fail "起 tsdb 失败" "up-tsdb"

  step "3 等 ${TD_PORT} 端口 + REST 双确认（最长 300 s）"
  if ! wait_td_ready 300; then
    printf '  [诊断] 300 s 内未就绪：\n'
    dump_forensics
    fail "干净卷上 taosd 仍不监听 ${TD_PORT} —— 问题不在数据，看上面启动日志" "notready"
  fi
  printf '  [OK] %s 监听中，REST code=0\n' "$TD_PORT"
fi

step "4 拉起其余容器"
( cd deploy && docker compose up -d ) || fail "拉起其余容器失败" "updeps"

step "5 等 readyz（最长 180 s，每 30 s 打印一次实际返回）"
deadline=$(( $(date +%s) + 180 )); n=0
while [ "$(date +%s)" -lt "$deadline" ]; do
  body="$(curl -sS -m 8 http://127.0.0.1:8080/readyz 2>&1 || true)"
  if printf '%s' "$body" | grep -q '"ready":true'; then printf '  %s\n' "$body"; break; fi
  n=$(( n + 1 ))
  if [ $(( n % 3 )) -eq 0 ]; then printf '  [%s] readyz：%s\n' "$(date +%H:%M:%S)" "${body:0:160}"; fi
  sleep 10
done
if ! curl -sS -m 8 http://127.0.0.1:8080/readyz 2>/dev/null | grep -q '"ready":true'; then
  printf '\n  [诊断] readyz 未就绪，api 日志尾部：\n'
  docker logs --tail 30 cdcim-api 2>&1 | sed 's/^/    /' || true
  fail "readyz 未就绪" "readyz"
fi

step "6 重建库表并冒烟（verify.sh quick，约 3 分钟）"
bash deploy/verify.sh quick || fail "verify.sh quick 未通过，见 deploy/logs/verify-latest.log" "quick"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

step "7 灌回数据（verify.sh full 300，约 10 分钟）"
bash deploy/verify.sh full 300 || fail "full 300 未通过（数据已写，判据未过，见 verify 日志）" "full300"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

step "8 收尾"
SUMMARY="step=done"
printf '[OK] 栈已恢复。再跑一次 DDL 探针确认能改标签：\n'
printf '     python scripts/probe_tdengine_ddl.py\n'
