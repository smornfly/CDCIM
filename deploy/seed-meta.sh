#!/usr/bin/env bash
# ============================================================
# T1.4 台账种子 + T1.5 回填预演（一条命令）
#
#   bash deploy/seed-meta.sh
#
# 做三件事：
#   1. 把 deploy/initdb/03-seed-meta.sql 灌进 PG（幂等，可重复执行）
#   2. 打印三张表的行数，确认 300 设备 / 2000 测点
#   3. 跑 python scripts/backfill_tags.py 预演（**不改任何数据**），
#      输出"需要改多少张子表、多少条 ALTER"
#
# 日志：deploy/logs/seed-meta-latest.log
# ============================================================
set -Eeuo pipefail

cd "$(dirname "$0")/.."
LOG_DIR="${CDCIM_LOG_DIR:-deploy/logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/seed-meta-$(date +%Y%m%d-%H%M%S).log"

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
  cp -f "$LOG" "$LOG_DIR/seed-meta-latest.log" 2>/dev/null || true
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code"
  printf '[日志] %s\n' "$LOG_DIR/seed-meta-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
fail() { printf '\n[FAIL] %s\n' "$1" >&2; SUMMARY="step=failed:$2"; exit 1; }

PG_DB="$(grep -E '^PG_DB=' deploy/.env | head -1 | cut -d= -f2)"
PG_USER="$(grep -E '^PG_USER=' deploy/.env | head -1 | cut -d= -f2)"
PG_PASSWORD="$(grep -E '^PG_PASSWORD=' deploy/.env | head -1 | cut -d= -f2)"
PG_DB="${PG_DB:-cdcim}"; PG_USER="${PG_USER:-cdcim}"

step "0 预检"
docker ps --filter name=cdcim-pg --format '  {{.Names}}  {{.Status}}' || true
[ -f deploy/initdb/03-seed-meta.sql ] || fail "缺 deploy/initdb/03-seed-meta.sql" "nosql"

step "1 灌入台账（幂等）"
SEED_OUT="$( cd deploy && docker compose exec -T pg psql -U "$PG_USER" -d "$PG_DB" \
              -v ON_ERROR_STOP=1 < initdb/03-seed-meta.sql 2>&1 )" && SEED_RC=0 || SEED_RC=$?
printf '%s\n' "$SEED_OUT"
if [ "$SEED_RC" -ne 0 ]; then
  # 只有真的是认证问题才回落 TCP；约束/语法错误重跑一遍毫无意义
  # （上一版把所有非零退出都当认证失败，同一个文件被执行了两次）
  if printf '%s' "$SEED_OUT" | grep -qiE 'authentication failed|no password supplied|peer authentication|password authentication'; then
    printf '\n  socket 认证受限，改用 TCP 重试\n'
    ( cd deploy && docker compose exec -T -e PGPASSWORD="$PG_PASSWORD" pg \
        psql -h 127.0.0.1 -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 \
        < initdb/03-seed-meta.sql ) || fail "TCP 方式写入 PG 仍失败" "seed"
  else
    fail "写入 PG 失败（上面是 psql 原始报错，不是认证问题）" "seed"
  fi
fi

step "2 核对行数"
(
  cd deploy
  docker compose exec -T -e PGPASSWORD="$PG_PASSWORD" pg \
    psql -h 127.0.0.1 -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 -c \
    "SELECT (SELECT count(*) FROM cdcim.space_node) AS space_node,
            (SELECT count(*) FROM cdcim.device)     AS device,
            (SELECT count(*) FROM cdcim.point_def)  AS point_def;"
) || fail "核对失败" "count"

step "3 T1.5 回填预演（不改数据）"
python scripts/backfill_tags.py || fail "回填预演失败（见上）" "dryrun"

SUMMARY="step=done"
printf '\n[OK] 台账已就绪，回填预演完成。确认数字后执行：\n'
printf '     python scripts/backfill_tags.py --apply\n'
