#!/usr/bin/env bash
# ============================================================
# CDCIM P4 链路定位（MQTT → collector → Redpanda → TDengine → API）
#
# 用途：verify.sh 的冒烟失败后，判断数据到底停在哪一段，而不是反复重跑。
# 用法：bash deploy/diagnose.sh
#
# 设计：五段各取一个"唯一判据"，任一段为否，后面就不必看了。
#   1 MQTT 到达   —— 另起一个订阅者，和 collector 一起收同一条消息
#   2 采集入站    —— collector 日志里的 received / parse_error
#   3 总线落地    —— telemetry.raw 的 HIGH-WATERMARK
#   4 时序入库    —— dcim.st_metric 行数（0 行 = 写库段失败）
#   5 接口可查    —— /readyz 与 /points/1001/latest 的实际响应
#
# 本脚本只读，不建表、不改配置；唯一的写操作是注入 1 条模拟报文。
# ============================================================
set -uo pipefail
export CDCIM_LOG_ACTIVE=1
cd "$(dirname "$0")"

# ---------- 日志：固定落盘，事后直接读文件 ----------
# 与 verify.sh 同一套口径：deploy/logs/diagnose-<时间戳>.log + diagnose-latest.log。
LOG_DIR="${CDCIM_LOG_DIR:-logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/diagnose-$(date +%Y%m%d-%H%M%S).log"

exec 3>&1 4>&2
exec > >(tee -a "$LOG") 2>&1
TEE_PID=$!

finish_log() {
  exec 1>&3 2>&4
  wait "$TEE_PID" 2>/dev/null || true
  cp -f "$LOG" "$LOG_DIR/diagnose-latest.log" 2>/dev/null || true
  ls -1t "$LOG_DIR"/diagnose-2*.log 2>/dev/null | tail -n +16 | xargs -r rm -f 2>/dev/null || true
  printf '\n[日志] %s\n' "$LOG"
  printf '[日志] %s（固定名，直接读这一份即可）\n' "$LOG_DIR/diagnose-latest.log"
}
trap finish_log EXIT

PORT="$(grep -E '^PORT_WEB=' .env 2>/dev/null | head -1 | cut -d= -f2)"
PORT="${PORT:-8080}"
BASE_URL="http://127.0.0.1:${PORT}"
MQTT_USER="$(grep -E '^MQTT_USER=' .env 2>/dev/null | head -1 | cut -d= -f2)"
MQTT_PASSWORD="$(grep -E '^MQTT_PASSWORD=' .env 2>/dev/null | head -1 | cut -d= -f2)"
TD_USER="$(grep -E '^TDENGINE_USER=' .env 2>/dev/null | head -1 | cut -d= -f2)"
TD_PASSWORD="$(grep -E '^TDENGINE_PASSWORD=' .env 2>/dev/null | head -1 | cut -d= -f2)"
TD_REST_PORT="$(grep -E '^PORT_TDENGINE_REST=' .env 2>/dev/null | head -1 | cut -d= -f2)"
TD_REST_PORT="${TD_REST_PORT:-6041}"

step() { printf '\n===== %s =====\n' "$1"; }
v() { case "${1:-}" in 1) printf '是' ;; *) printf '否' ;; esac; }

# 与 verify.sh 同一套逻辑：root 口令被 ALTER 过之后，不带 -p 的 CLI 连不上。
ts_exec() {
  local sql="$1" out
  out="$(docker exec cdcim-tsdb taos -h cdcim-tsdb -s "$sql" 2>&1 || true)"
  if [ -z "$out" ] || printf '%s' "$out" \
       | grep -qiE 'authentication failure|invalid password|failed to connect|unable to establish'; then
    docker exec cdcim-tsdb taos -h cdcim-tsdb -u root -p"${TD_PASSWORD}" -s "$sql" 2>&1 || true
  else
    printf '%s\n' "$out"
  fi
}

OK_MQTT=0; OK_RECV=0; OK_KAFKA=0; OK_TD=0; OK_API=0

step "0 容器状态"
docker compose --env-file .env ps --format '{{.Service}}  {{.Status}}' || true

# ---------------------------------------------------------------- 1 MQTT
step "1 MQTT 段：旁路订阅 cdcim/# 的同时注入 1 条"
PROBE="$(mktemp)"
# 口令经 stdin 传入容器，不出现在命令行与日志里
printf '%s' "$MQTT_PASSWORD" | docker exec -i -e MU="$MQTT_USER" cdcim-mqtt sh -c \
  'read -r MP; exec mosquitto_sub -h 127.0.0.1 -p 1883 -t "cdcim/#" -C 1 -W 12 -u "$MU" -P "$MP" -v' \
  >"$PROBE" 2>&1 &
PROBE_PID=$!
sleep 2
CDCIM_MQTT_USERNAME="$MQTT_USER" CDCIM_MQTT_PASSWORD="$MQTT_PASSWORD" \
  python3 ../tools/simulator/main.py --devices 1 --points 1 --only-point-id 1001 \
  --fixed-value 42.5 --duration 2 --drain-seconds 0.5 2>&1 | tail -2
wait "$PROBE_PID" 2>/dev/null || true
if [ -s "$PROBE" ]; then
  OK_MQTT=1
  printf '订阅端收到（topic + 载荷前 160 字）：\n'
  cut -c1-160 "$PROBE" | head -2
else
  printf '订阅端 12 秒内未收到任何 cdcim/# 报文 → 问题在模拟器→broker 这一段\n'
fi
rm -f "$PROBE"

# ---------------------------------------------------------------- 2 采集
step "2 采集段：collector 计数与错误"
docker logs --tail 400 cdcim-collector 2>&1 | grep -E 'collector_stats' | tail -1 || printf '（还没有 collector_stats，说明进程未跑满 30 s）\n'
docker logs --tail 400 cdcim-collector 2>&1 | grep -E 'parse_error|payload_invalid|topic_unexpected|kafka_send_failed|mqtt_disconnected|buffer_overflow' | tail -5 || true
LAST_RECV="$(docker logs --tail 400 cdcim-collector 2>&1 | grep -oE '"received": ?[0-9]+' | grep -oE '[0-9]+$' | tail -1)"
if [ "${LAST_RECV:-0}" -gt 0 ]; then OK_RECV=1; fi
printf '最新 received 计数：%s\n' "${LAST_RECV:-未取到}"

# ---------------------------------------------------------------- 3 总线
step "3 总线段：telemetry.raw 高水位"
timeout 15 docker exec cdcim-broker rpk topic describe telemetry.raw -p 2>&1 | head -6 || true
HW="$(timeout 15 docker exec cdcim-broker rpk topic describe telemetry.raw -p 2>&1 | awk 'NR>1 && $0 ~ /^[0-9]/ {s+=$NF} END {print s+0}')"
printf '累计写入条数（高水位合计）：%s\n' "${HW:-0}"
if [ "${HW:-0}" -gt 0 ]; then OK_KAFKA=1; fi

# ---------------------------------------------------------------- 4 时序库
step "4 时序库段：stream 写库错误、超级表、行数、REST 认证"
docker logs --tail 400 cdcim-stream 2>&1 \
  | grep -E 'tdengine_write_failed|sample_invalid|window_write_failed|offset_commit_failed' | tail -5 \
  || printf '（stream 日志里没有写库失败记录）\n'
ts_exec "SHOW dcim.stables" | tail -8 || true
ts_exec "SELECT COUNT(*) FROM dcim.st_metric" | tail -6 || true
ROWCNT="$(ts_exec "SELECT COUNT(*) FROM dcim.st_metric" | grep -oE '\| *[0-9]+ *\|' | tail -1 | tr -dc '0-9')"
printf 'dcim.st_metric 行数：%s\n' "${ROWCNT:-0}"
if [ "${ROWCNT:-0}" -gt 0 ]; then OK_TD=1; fi

# REST 段是 stream/api 真正走的路：CLI 能连不代表 REST 能过认证
printf 'REST /rest/sql（端口 %s，账号 %s）：\n' "$TD_REST_PORT" "${TD_USER:-root}"
TD_USER="$TD_USER" TD_PASSWORD="$TD_PASSWORD" TD_REST_PORT="$TD_REST_PORT" python3 - <<'PY' || true
import base64, json, os, urllib.error, urllib.request

user = os.environ.get("TD_USER") or "root"
password = os.environ.get("TD_PASSWORD") or ""
port = os.environ.get("TD_REST_PORT") or "6041"
auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
request = urllib.request.Request(
    f"http://127.0.0.1:{port}/rest/sql",
    data=b"SELECT server_version()",
    headers={"Authorization": auth},
)
try:
    body = json.load(urllib.request.urlopen(request, timeout=5))
except urllib.error.HTTPError as exc:      # 401/403 也会带 JSON 体
    body = json.loads(exc.read() or b"{}")
except Exception as exc:                    # noqa: BLE001
    print(f"REST 不可达：{type(exc).__name__} {exc}")
    raise SystemExit(0)
print(json.dumps({"code": body.get("code"), "desc": body.get("desc")}, ensure_ascii=False))
print("→ REST 与口令正常" if body.get("code") == 0
      else "→ 认证失败：库内 root 口令与 .env 的 TDENGINE_PASSWORD 不一致")
PY

# ---------------------------------------------------------------- 5 接口
step "5 接口段：readyz 与 latest"
API_CODE_FILE="$(mktemp)"
python3 - "$BASE_URL" "$API_CODE_FILE" <<'PY' || true
import sys

sys.path.insert(0, "../scripts")
from _common import bearer_headers, http_request, obtain_token

base, out = sys.argv[1], sys.argv[2]
token = obtain_token(base, 10)
with open(out, "w", encoding="utf-8") as fh:
    for path in ("/readyz", "/api/v1/points/1001/latest"):
        r = http_request(base, path, 10, headers=bearer_headers(token))
        print(f"{path} -> HTTP {r.status}  {str(r.body)[:240]}")
        fh.write(f"{path} {r.status}\n")
PY
if grep -q '/api/v1/points/1001/latest 200' "$API_CODE_FILE" 2>/dev/null; then OK_API=1; fi
rm -f "$API_CODE_FILE"

# ---------------------------------------------------------------- 判读
step "6 判读"
printf '%-6s %-14s %s\n' '段' '结论' '否定时的下一步'
printf '%-6s %-14s %s\n' '1 MQTT' "$(v $OK_MQTT) 到达" '否：模拟器 --topic-prefix 与 broker 认证；mosquitto 日志看 denied'
printf '%-6s %-14s %s\n' '2 采集' "$(v $OK_RECV) 入站" '否：collector 订阅模式 CDCIM_MQTT_TOPIC_PATTERN 与 topic 层级'
printf '%-6s %-14s %s\n' '3 总线' "$(v $OK_KAFKA) 落地" '否：collector → cdcim-broker:9092 网络与 kafka_send_failed 日志'
printf '%-6s %-14s %s\n' '4 入库' "$(v $OK_TD) 写入" '否：stream 日志 tdengine_write_failed（SQL 与 TAG 合法性）'
printf '%-6s %-14s %s\n' '5 接口' "$(v $OK_API) 可查" '否：看 /readyz 的 checks，503 多为子表不存在或 TDengine 连接'
printf '\n把以上全部输出贴回即可定位；本脚本不改任何状态。\n'
