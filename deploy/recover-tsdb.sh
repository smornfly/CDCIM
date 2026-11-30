#!/usr/bin/env bash
# ============================================================
# TDengine 故障恢复：诊断 → 尝试重启 → 必要时重建数据卷 → 重灌数据
#
#   bash deploy/recover-tsdb.sh
#
# 背景（2026-11-30）：taosd 进程在，但 vnode 掉线（error_code=32
# "some vnode/qnode/mnode(s) out of service"），mnode 反复
# "valid dbinfo ... numOfTables:0" 重建元数据，DESCRIBE 要 1m45s。
# 两次 restart 无效，判断为磁盘上的 vnode 元数据损坏。
#
# ⚠️ 本脚本在第 3 步会删除 TDengine 数据卷（约 25 万行测试数据），
#    并给出 20 秒倒计时供 Ctrl-C 中止。库内数据全部可由模拟器重生成，
#    验证结论已固化在 deploy/logs/ 与 TEST-01，不依赖库内数据。
#
# 全程输出实时写入 deploy/logs/recover-tsdb-<时间戳>.log
# ============================================================
set -Eeuo pipefail

cd "$(dirname "$0")/.."
REPO="$(pwd)"
LOG_DIR="${CDCIM_LOG_DIR:-deploy/logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/recover-tsdb-$(date +%Y%m%d-%H%M%S).log"

exec 3>&1 4>&2
exec > >(tee -a "$LOG") 2>&1
TEE_PID=$!
export CDCIM_LOG_ACTIVE=1

SUMMARY="step=start"
finish_log() {
  local code=$?
  exec 1>&3 2>&4
  wait "$TEE_PID" 2>/dev/null || true
  cp -f "$LOG" "$LOG_DIR/recover-tsdb-latest.log" 2>/dev/null || true
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code"
  printf '[日志] %s\n' "$LOG_DIR/recover-tsdb-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
die()  { printf '\n[FAIL] %s\n' "$1" >&2; SUMMARY="step=failed:$2"; exit 1; }

TD_REST="http://127.0.0.1:$(grep -E '^PORT_TDENGINE_REST=' deploy/.env 2>/dev/null | cut -d= -f2 || echo 6041)"
TD_PASS="$(grep -E '^TDENGINE_PASSWORD=' deploy/.env 2>/dev/null | cut -d= -f2)"
TD_REST="${TD_REST:-http://127.0.0.1:6041}"

probe() {   # probe <sql> <timeout> -> 打印 "code:<n>"
  curl -sS -m "${2:-30}" -u "root:${TD_PASS}" -d "$1" "$TD_REST" 2>/dev/null \
    | sed -n 's/.*"code":\([0-9-]*\).*/\1/p' | head -1
}

wait_ready() {   # wait_ready <seconds>
  local deadline=$(( $(date +%s) + $1 ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if curl -sS -m 5 http://127.0.0.1:8080/readyz 2>/dev/null | grep -q '"tdengine":"ok"'; then
      return 0
    fi
    sleep 5
  done
  return 1
}

step "0 现状快照"
docker ps --filter name=cdcim-tsdb --format '  {{.Names}}  {{.Status}}'
printf '  容器重启次数/OOM：'
docker inspect cdcim-tsdb --format 'restarts={{.RestartCount}} oom={{.State.OOMKilled}}' 2>/dev/null || true

step "1 原生连接诊断（绕开已堵的 taosAdapter）"
printf '  --- show vgroups ---\n'
docker exec cdcim-tsdb taos -s "show vgroups" 2>&1 | tail -12 | sed 's/^/    /' || true
printf '  --- show dnodes ---\n'
docker exec cdcim-tsdb taos -s "show dnodes" 2>&1 | tail -8 | sed 's/^/    /' || true

C_VG=$(docker exec cdcim-tsdb taos -s "show vgroups" 2>&1 | grep -c "ready" || true)
printf '\n  含 ready 的 vgroup 行数：%s\n' "${C_VG:-0}"

step "2 REST 探针（一条，30 s 超时，不重试）"
CODE="$(probe "SELECT COUNT(*) FROM dcim.m_1001" 30)"
printf '  SELECT COUNT(*) FROM dcim.m_1001 -> code=%s\n' "${CODE:-timeout}"

NEED_REBUILD=1
if [ "${CODE:-}" = "0" ] && [ "${C_VG:-0}" -gt 0 ]; then
  NEED_REBUILD=0
fi

if [ "$NEED_REBUILD" -eq 0 ]; then
  SUMMARY="step=healthy"
  printf '\n[OK] vnode 在服务状态，REST 可查，无需重建。\n'
  printf '     如需进一步验证 DDL 能力：python scripts/probe_tdengine_ddl.py\n'
  exit 0
fi

step "3 重建数据卷（不可恢复，20 秒后开始）"
VOL="$(docker volume ls --format '{{.Name}}' | grep -E '_tdengine-data$' | head -1)"
if [ -z "$VOL" ]; then die "找不到 tdengine-data 卷，请人工确认 compose 项目名" "novol"; fi
printf '  将删除数据卷：%s\n' "$VOL"
printf '  库内为可重生成的测试数据（约 25 万行），验证结论已固化在 deploy/logs/。\n'
printf '  如要中止，现在按 Ctrl-C（20 秒）...\n'
for i in $(seq 20 -1 1); do printf '\r  倒计时 %2d s ' "$i"; sleep 1; done
printf '\n'

cd deploy
docker compose down || die "docker compose down 失败" "down"
docker volume rm "$VOL" || die "删除卷失败：$VOL" "rmvol"
docker compose up -d || die "docker compose up 失败" "up"
cd "$REPO"

step "4 等 TDengine 就绪（最长 240 s）"
if ! wait_ready 240; then
  printf '  readyz 未在 240 s 内变为 ok，最后 40 行日志：\n'
  docker logs --tail 40 cdcim-tsdb 2>&1 | sed 's/^/    /' || true
  die "重建后仍未就绪，需要看上面日志" "notready"
fi
printf '  [OK] readyz 中 tdengine=ok\n'

step "5 重建库表并做健康冒烟（verify.sh quick，约 3 分钟）"
bash deploy/verify.sh quick || die "verify.sh quick 未通过" "quick"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

step "6 灌回数据（verify.sh full 300，约 10 分钟）"
bash deploy/verify.sh full 300 || die "full 300 未通过（数据已灌入，但判据未过，需看 verify 日志）" "full300"
grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" | sed 's/^/  /' || true

SUMMARY="step=done"
printf '\n[OK] 恢复完成。下一步：python scripts/probe_tdengine_ddl.py 验证 DDL 能力\n'
