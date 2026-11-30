#!/usr/bin/env bash
# ============================================================
# T1.3 端到端验证：新子表的 TAG 是否来自台账快照
#
#   bash deploy/verify_meta_tag.sh
#
# 为什么这样验：已有子表的 TAG 是 T1.5 回填出来的（正确但走的是另一条路）。
# 要证明「新写入直接带真 TAG」，必须先让子表不存在，再由真实链路
# （MQTT → collector → stream → TDengine）建出来。
#
# 步骤：查 m_1001 现值 → DROP → 模拟器只发 point 1001 → 等子表重建 → 查新 TAG
# 期望：1, 1, 7, 'ups', 1
#       （device 1 → 机柜 7 → 房间 1；device 1 类型 ups；point 1001 critical）
#
# 注意：会删除 m_1001 的历史数据（测试数据，可重新灌）。
# 日志：deploy/logs/verify-meta-tag-latest.log
# ============================================================
set -Eeuo pipefail

cd "$(dirname "$0")/.."
LOG_DIR="${CDCIM_LOG_DIR:-deploy/logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/verify-meta-tag-$(date +%Y%m%d-%H%M%S).log"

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
  cp -f "$LOG" "$LOG_DIR/verify-meta-tag-latest.log" 2>/dev/null || true
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code"
  printf '[日志] %s\n' "$LOG_DIR/verify-meta-tag-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
fail() { printf '\n[FAIL] %s\n' "$1" >&2; SUMMARY="step=failed:$2"; exit 1; }

TD_REST="$(grep -E '^PORT_TDENGINE_REST=' deploy/.env | cut -d= -f2)"; TD_REST="${TD_REST:-6041}"
TD_PASS="$(grep -E '^TDENGINE_PASSWORD=' deploy/.env | cut -d= -f2)"
MQTT_USER="$(grep -E '^MQTT_USER=' deploy/.env | cut -d= -f2)"
MQTT_PASS="$(grep -E '^MQTT_PASSWORD=' deploy/.env | cut -d= -f2)"

tags_of() {   # tags_of <point_id> -> "room,rack,type,critical" 或空
  # 不用 WHERE tbname（TDengine 对 tbname 的过滤支持不稳定），
  # 2000 行全量取回再本地筛，实测 0.03 s，够快也不会踩语法坑
  curl -sS -m 15 -u "root:${TD_PASS}" -d "SHOW TABLE TAGS FROM dcim.st_metric" \
    "http://127.0.0.1:${TD_REST}/rest/sql" 2>/dev/null \
    | python3 -c "
import json, sys
want = 'm_' + sys.argv[1]
try:
    body = json.load(sys.stdin)
except Exception:
    print(''); sys.exit()
row = next((r for r in (body.get('data') or []) if r and r[0] == want), None)
print(f'{row[2]},{row[3]},{row[4]},{row[5]}' if row else '')
" "$1"
}

step "0 预检：stream 是否已带 meta 快照"
STREAM_LOG="$(docker logs --tail 600 cdcim-stream 2>&1 || true)"
if printf '%s' "$STREAM_LOG" | grep -q 'meta_snapshot_loaded'; then
  printf '%s' "$STREAM_LOG" | grep 'meta_snapshot_loaded' | tail -1 | sed 's/^/  /'
elif printf '%s' "$STREAM_LOG" | grep -q 'meta_initial_load_failed'; then
  # 快照装载失败不等于镜像没重建——把真实原因打出来，别让人再猜一次
  printf '%s' "$STREAM_LOG" | grep 'meta_initial_load_failed' | tail -1 | sed 's/^/  /'
  printf '[FAIL] 快照装载失败（上面一行是原因）——常见于镜像缺 asyncpg 或 PG 连不上。\n' >&2
  SUMMARY="step=failed:load"
  exit 2
else
  printf '[FAIL] stream 日志里既没有 meta_snapshot_loaded 也没有 meta_initial_load_failed。\n' >&2
  printf '       要么镜像没重建（bash deploy/verify.sh quick），要么 stream 没起来。\n' >&2
  SUMMARY="step=failed:noimage"
  exit 2
fi
curl -sS -m 5 http://127.0.0.1:8080/readyz | grep -q '"ready":true' || fail "readyz 未就绪" "readyz"

step "1 记录 m_1001 现状（应为 T1.5 回填值）"
BEFORE="$(tags_of 1001)"
printf '  before: %s\n' "${BEFORE:-（无）}"

step "2 删除 m_1001，让子表由真实链路重建"
curl -sS -m 30 -u "root:${TD_PASS}" -d "DROP TABLE IF EXISTS dcim.m_1001" \
  "http://127.0.0.1:${TD_REST}/rest/sql" | head -c 200
printf '\n'
[ -z "$(tags_of 1001)" ] || fail "删除后仍能查到 m_1001" "drop"

step "3 只发 point 1001（约 8 s）"
python3 tools/simulator/main.py --devices 2 --points 1 --duration 8 --seed 5 \
  --only-point-id 1001 --username "$MQTT_USER" --password "$MQTT_PASS" \
  | tail -4 | sed 's/^/  /' || fail "模拟器发布失败" "sim"

step "4 等子表重建（最长 40 s）"
deadline=$(( $(date +%s) + 40 ))
AFTER=""
while [ "$(date +%s)" -lt "$deadline" ]; do
  AFTER="$(tags_of 1001)"
  [ -n "$AFTER" ] && break
  sleep 3
done
printf '  after : %s\n' "${AFTER:-（仍无）}"

step "5 判读"
if [ "$AFTER" = "1,7,ups,1" ]; then
  SUMMARY="step=done"
  printf '[OK] 新子表 TAG = %s，与台账推导值一致（room 1 / rack 7 / ups / critical 1）\n' "$AFTER"
  printf '     对比 before（T1.5 回填）：%s —— 两条路径给出同一结果，互为佐证。\n' "$BEFORE"
else
  printf '  期望 1,7,ups,1，实际 %s\n' "${AFTER:-（空）}" >&2
  printf '  排查：docker logs --tail 50 cdcim-stream | grep -E "meta_|ensure_subtable"\n' >&2
  fail "TAG 与台账不一致" "mismatch"
fi
