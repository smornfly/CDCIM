#!/usr/bin/env bash
# CDCIM P4 一键验证（在 WSL / Ubuntu 24.04 中执行）
#   bash deploy/verify.sh quick            # 只验启动 + 健康 + 冒烟（约 2~3 分钟）
#   bash deploy/verify.sh full 60          # 再做断网补传，60 秒断链冒烟（不是 30 min 验收）
#   bash deploy/verify.sh full 300 200     # 中等规模探吞吐：断链 300 s，200 测点
#   bash deploy/verify.sh full 1800        # 正式补传验收（默认 2000 测点，墙钟约 40 min）
#
# 日志：全部输出自动落到 deploy/logs/verify-<时间戳>.log，并刷新同目录的 verify-latest.log。
#      终端不必加 tee / tail —— 事后直接读 verify-latest.log 即可；换目录用 CDCIM_LOG_DIR。
#      末尾会写一行 [SUMMARY] mode=… health=… smoke=… backfill=…（退出码），便于机器判读。
set -Eeuo pipefail

MODE="${1:-quick}"
DROP_SECONDS="${2:-60}"
POINTS="${3:-}"          # 留空则由 verify_backfill.py 用默认值（2000，容量口径）
cd "$(dirname "$0")"

# ---------- 日志：固定落盘，事后直接读文件，不必从终端拷贝 ----------
# 每次运行写 deploy/logs/verify-<时间戳>.log，同时刷新 verify-latest.log。
# 换目录：CDCIM_LOG_DIR=/abs/path bash deploy/verify.sh ...
LOG_DIR="${CDCIM_LOG_DIR:-logs}"
mkdir -p "$LOG_DIR"
# 转成绝对路径：脚本后面会 cd 到仓库根，相对路径在收尾时就指错地方了
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/verify-$(date +%Y%m%d-%H%M%S).log"
# 子脚本（check_stack / smoke_e2e / verify_backfill）不再各自建日志：
# 父进程这份已经包含它们的全部输出，重复落盘只会产出碎片。
export CDCIM_LOG_ACTIVE=1

exec 3>&1 4>&2                      # 备份原 stdout/stderr，供收尾时输出提示
exec > >(tee -a "$LOG") 2>&1
TEE_PID=$!

HC="skip"; SM="skip"; BF="skip"    # 三个判据的退出码，供收尾时汇总

finish_log() {
  # 先把摘要写进日志（此时 stdout 仍接着 tee），再断开 tee，避免摘要缺失
  printf '\n[SUMMARY] mode=%s health=%s smoke=%s backfill=%s\n' "$MODE" "$HC" "$SM" "$BF"
  printf '[SUMMARY] log=%s\n' "$LOG"
  exec 1>&3 2>&4                    # 断开 tee，避免下面的提示被写进日志
  wait "$TEE_PID" 2>/dev/null || true   # 等 tee 落盘完再复制，否则 latest 会截尾
  # /mnt/e 是 drvfs，默认不支持软链接，直接复制一份固定名
  cp -f "$LOG" "$LOG_DIR/verify-latest.log" 2>/dev/null || true
  ls -1t "$LOG_DIR"/verify-2*.log 2>/dev/null | tail -n +16 | xargs -r rm -f 2>/dev/null || true
  printf '\n[日志] %s\n' "$LOG"
  printf '[日志] %s（固定名，直接读这一份即可）\n' "$LOG_DIR/verify-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }

step 0 "环境检查"
command -v docker >/dev/null 2>&1 || fail "缺少 docker，请先安装（参考官方文档或 Docker Desktop 集成）"

# 解释器统一：conda base → 仓库 .venv → 系统 python3（模拟器要 paho-mqtt）。
# 不做这一步的后果是"换个没激活环境的终端跑，check_stack 全绿、冒烟报缺 paho-mqtt"，
# 失败点离真因很远。这里显式选定并自检，失败信息直接给出修法。
REPO_DIR="$(cd .. && pwd)"
if [ -n "${CONDA_PREFIX:-}" ] && [ -x "$CONDA_PREFIX/bin/python3" ]; then
  PY="$CONDA_PREFIX/bin/python3"
  printf '[OK] 解释器：conda 环境 %s\n' "${CONDA_DEFAULT_ENV:-$CONDA_PREFIX}"
elif [ -x "$REPO_DIR/.venv/bin/python3" ]; then
  PY="$REPO_DIR/.venv/bin/python3"
  printf '[OK] 解释器：仓库虚拟环境 .venv\n'
else
  PY="$(command -v python3 || true)"
  [ -n "$PY" ] || fail "找不到 python3：apt install python3，或跑 deploy/setup-wsl-conda.sh 建 conda base"
  printf '[WARN] 未命中 conda 环境，使用系统 python3（%s）\n' "$PY"
fi
"$PY" -c "import paho.mqtt.client" 2>/dev/null || fail \
  "当前解释器（$PY）缺 paho-mqtt，模拟器无法发布报文。修法：① bash deploy/setup-wsl-conda.sh（推荐，一次配好 base 与清华源）；或 ② $PY -m pip install paho-mqtt"
docker info >/dev/null 2>&1 || fail "Docker daemon 未运行：sudo service docker start 或打开 Docker Desktop 集成"
docker compose version || fail "需要 Docker Compose v2（docker compose，不是 docker-compose）"
printf '[OK] %s\n' "$(docker --version)"

step 1 "准备 .env"
if [ ! -f .env ]; then
  cp .env.example .env
  printf '[WARN] 已由 .env.example 生成 .env，请编辑其中的 CHANGE_ME_* 密码后重新执行本脚本。\n'
  exit 2
fi
if grep -Eq '^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*=.*CHANGE_ME' .env; then
  fail '.env 中仍有 CHANGE_ME_* 占位密码，请先填写真实密码'
fi
printf '[OK] .env 已就绪（未回显内容）\n'

step 2 "构建与配置校验"
# 以下内联 Makefile 的目标，使本脚本在没有 make 的最小 Ubuntu 上也能跑。
if [ ! -f mosquitto/passwd ]; then
  MQTT_USER="$(grep -E '^MQTT_USER=' .env | head -1 | cut -d= -f2)"
  MQTT_PASSWORD="$(grep -E '^MQTT_PASSWORD=' .env | head -1 | cut -d= -f2)"
  printf '==> 生成 mosquitto/passwd（用户 %s）\n' "$MQTT_USER"
  docker run --rm -v "$(pwd)/mosquitto:/mosquitto/config" eclipse-mosquitto:2.0 \
    mosquitto_passwd -b -c /mosquitto/config/passwd "$MQTT_USER" "$MQTT_PASSWORD"
else
  printf '==> mosquitto/passwd 已存在，跳过\n'
fi
docker compose build collector stream api
docker compose --env-file .env config -q || fail 'compose 配置校验失败'

step 3 "启动容器"
docker compose --env-file .env up -d

step 4 "等待健康（最长 120 秒）"
for i in $(seq 1 60); do
  bad="$(docker compose --env-file .env ps --format '{{.Service}} {{.Status}}' | grep -v '^collector-init ' | grep -Eic 'unhealthy|restarting|exited|dead|health: starting' || true)"
  if [ "${bad:-0}" -eq 0 ]; then break; fi
  printf '  仍有 %s 个容器未就绪，等待 3 秒（%s/60）\n' "$bad" "$i"
  sleep 3
done
docker compose --env-file .env ps
if docker compose --env-file .env ps --format '{{.Service}} {{.Status}}' | grep -v '^collector-init ' | grep -Eiq 'unhealthy|restarting|exited|dead|health: starting'; then
  fail '容器未全部就绪，先看上面列表，再用 docker compose --env-file .env logs <服务名> 查日志'
fi
printf '[OK] 容器全部就绪\n'

# nginx.conf 是挂载文件，改内容不会触发容器重建，必须显式 reload 才生效；
# 不 reload 时新增的 /readyz 转发仍是旧配置，问题会被误判成"API 挂了"。
printf '==> 校验并重载反向代理配置\n'
docker compose --env-file .env exec -T nginx nginx -t 2>&1 | sed 's/^/    /' \
  || fail 'nginx 配置语法错误：看上面 nginx -t 的报错行'
docker compose --env-file .env exec -T nginx nginx -s reload 2>&1 | sed 's/^/    /' || true
printf '[OK] 反向代理已重载\n'

step 5 "初始化 topic 与时序库"
printf '==> 初始化 Redpanda 主题（13 个）\n'
docker compose exec -T broker sh -s < redpanda/bootstrap.sh
printf '==> 初始化 TDengine 4 库与超级表\n'
TD_PASSWORD="$(grep -E '^TDENGINE_PASSWORD=' .env | head -1 | cut -d= -f2)"
TD_REST_PORT="$(grep -E '^PORT_TDENGINE_REST=' .env | head -1 | cut -d= -f2)"
TD_REST_PORT="${TD_REST_PORT:-6041}"

# tsdb 的 SQL 入口：root 口令被 ALTER 过之后，不带 -p 的 CLI 会认证失败。
# 先试默认连接，失败再带 .env 口令重试，保证本脚本在"首次运行"和"之后每次运行"都成立。
ts_exec() {
  local sql="$1" out
  out="$(docker exec cdcim-tsdb taos -h cdcim-tsdb -s "$sql" 2>&1 || true)"
  # 输出为空或含认证失败特征，都退回带口令的连接（口令格式不同版本措辞不同，故按特征匹配）
  if [ -z "$out" ] || printf '%s' "$out" \
       | grep -qiE 'authentication failure|invalid password|failed to connect|unable to establish'; then
    out="$(docker exec cdcim-tsdb taos -h cdcim-tsdb -u root -p"${TD_PASSWORD}" -s "$sql" 2>&1 || true)"
  fi
  # 必须滤掉 CLI 的横幅与语句回显。回显形如 `taos> SHOW dcim_1m.stables`，
  # 里面带着库名表名，`grep st_metric` 会永远命中——于是"库是空的"被误判成
  # "表存在"（2026-11-30 实测：跳过建表后紧接着报 dcim_1m 缺表，自相矛盾）。
  printf '%s\n' "$out" \
    | grep -vE '^taos>|^Welcome to the TDengine|^Copyright \(c\)' || true
}

# REST 探针：不经 CLI，输出干净、耗时 20 ms 级。口令先用 .env，失败再试镜像默认
# （全新数据卷上 root 还是 taosdata，ALTER USER 之前只能用它）。
td_rest() {
  local sql="$1" body
  body="$(curl -sS -m 20 -u "root:${TD_PASSWORD}" -d "$sql" \
          "http://127.0.0.1:${TD_REST_PORT}/rest/sql" 2>/dev/null || true)"
  printf '%s' "$body" | grep -q '"code":0' && { printf '%s\n' "$body"; return 0; }
  body="$(curl -sS -m 20 -u "root:taosdata" -d "$sql" \
          "http://127.0.0.1:${TD_REST_PORT}/rest/sql" 2>/dev/null || true)"
  printf '%s\n' "$body"
}

# taos 3.3 CLI 在 stdin 非 TTY 时只打印横幅不执行 SQL，必须用 -s 显式传入；
# 但把整份多行 SQL 灌给单个 -s 时，注释里的分号会被当成语句边界，日志里出现
# 一串 "Incomplete SQL statement"。故先拆成单条语句（去行注释）再逐条执行，
# 并且逐条检查 "DB error" —— docker exec 的退出码对 SQL 报错恒为 0，不看输出等于没验。
# 已初始化则整段跳过：CREATE STABLE 即使带 IF NOT EXISTS 也会访问 vgroup，
# 而 vgroup 在 tsdb 重启后的恢复窗口里会短暂 "out of service"（实测 10 s 后报错），
# 与「是否需要建表」无关。四个库都在就说明建过了，没必要再碰一次。
DDL_NEEDED=1
if ts_exec "SHOW dcim.stables"    | grep -q 'st_metric' \
   && ts_exec "SHOW dcim_1m.stables" | grep -q 'st_metric' \
   && ts_exec "SHOW dcim_5m.stables" | grep -q 'st_metric' \
   && ts_exec "SHOW dcim_1h.stables" | grep -q 'st_metric'; then
  DDL_NEEDED=0
  printf '[OK] 4 库与超级表已存在，跳过建库建表\n'
fi

if [ "$DDL_NEEDED" -eq 1 ]; then
# dnode 未 ready 就下发 DDL，CREATE DATABASE 会阻塞约 65 s 后返回
# "some vnode/qnode/mnode(s) out of service" —— vgroup 要落在 dnode 上，
# 而 SHOW DATABASES 能通只说明 mnode 在，不代表 dnode 可分配资源。
# 注意：必须用 ts_exec（带口令回退），否则第二次运行（口令已 ALTER 过）
# 会因 Authentication failure 永远等不到 ready —— 2026-11-30 踩过。
printf '==> 等待 dnode ready\n'
DNODE_OUT=""
deadline=$(( $(date +%s) + 180 ))
while [ "$(date +%s)" -lt "$deadline" ]; do
  DNODE_OUT="$(ts_exec "SHOW DNODES")"
  if printf '%s' "$DNODE_OUT" | grep -qi 'ready'; then
    printf '[OK] dnode ready\n'
    break
  fi
  sleep 5
done
printf '%s' "$DNODE_OUT" | grep -qi 'ready' || \
  fail "dnode 180 s 内未进入 ready，CREATE DATABASE 必然失败。当前 SHOW DNODES：
$(printf '%s' "$DNODE_OUT" | tail -5)"

STMT_FILE="$(mktemp)"
"$PY" - "$STMT_FILE" <<'PY'
import re
import sys

raw = open("initdb/02-tdengine.sql", encoding="utf-8").read()
body = "\n".join(line.split("--", 1)[0] for line in raw.splitlines())
statements = [re.sub(r"\s+", " ", s).strip() for s in body.split(";")]
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    for statement in statements:
        if statement:
            handle.write(statement + "\n")
PY
while IFS= read -r stmt; do
  OUT="$(ts_exec "$stmt")"
  # vgroup 恢复期会短暂 out of service：重试 3 次（每次 10 s）再判失败
  attempt=1
  while printf '%s' "$OUT" | grep -q 'out of service' && [ "$attempt" -le 3 ]; do
    printf '  [WARN] vgroup 暂不可用，10 s 后重试（%d/3）\n' "$attempt"
    sleep 10
    OUT="$(ts_exec "$stmt")"
    attempt=$(( attempt + 1 ))
  done
  if printf '%s' "$OUT" | grep -q 'DB error'; then
    printf '%s\n' "$OUT"
    fail "TDengine 初始化语句执行失败：${stmt:0:120}"
  fi
done < "$STMT_FILE"
rm -f "$STMT_FILE"
fi   # DDL_NEEDED
# 4 库 4 超级表逐个点名核对：只数 "Create OK" 会被跳过的语句骗过去
for db in dcim dcim_1m dcim_5m dcim_1h; do
  STABLE_OUT="$(td_rest "SHOW ${db}.stables")"
  printf '%s' "$STABLE_OUT" | grep -q '"st_metric' \
    || fail "${db} 缺超级表 st_metric*。实际返回：$(printf '%s' "$STABLE_OUT" | head -c 200)"
done
printf '[OK] 4 库与 4 张超级表齐全\n'

# root 口令必须与 .env 对齐：stream/api 走 REST（6041）口令认证，而 CLI 走本地 socket
# 不看口令——两者不一致时容器全绿、库里一行数据都没有、查询接口 503，是最难定位的一类假健康。
printf '==> 同步 root 口令到 .env 取值\n'
# 输出不吞掉：口令格式不合规（字符类别不足）时，只有这一行能看出原因。
ts_exec "ALTER USER root PASS '${TD_PASSWORD}'" | sed 's/^/    /'
TD_PASSWORD="$TD_PASSWORD" TD_REST_PORT="$TD_REST_PORT" "$PY" - <<'PY' || fail "TDengine REST 认证未通过（见上方 ALTER 输出）：口令格式不合规或库内 root 口令与 .env 不一致，stream/api 会全部 503"
import base64, json, os, sys, urllib.request

password = os.environ["TD_PASSWORD"]
port = os.environ["TD_REST_PORT"]
auth = "Basic " + base64.b64encode(f"root:{password}".encode()).decode()
request = urllib.request.Request(
    f"http://127.0.0.1:{port}/rest/sql",
    data=b"SELECT server_version()",
    headers={"Authorization": auth},
)
try:
    body = json.load(urllib.request.urlopen(request, timeout=5))
except Exception as exc:  # noqa: BLE001 - 只关心"通不通"，异常类型不重要
    print(f"[FAIL] REST 请求异常：{type(exc).__name__}")
    sys.exit(1)
if body.get("code") != 0:
    print(f"[FAIL] REST 返回 {body.get('code')}: {body.get('desc')}")
    sys.exit(1)
PY
printf '[OK] REST 认证通过\n'
printf '==> PostgreSQL 18 张表由镜像首次启动时自动建好\n'

PORT="$(grep -E '^PORT_WEB=' .env | head -1 | cut -d= -f2)"
PORT="${PORT:-8080}"
export CDCIM_BASE_URL="http://127.0.0.1:${PORT}"
# 模拟器在宿主侧运行，需从 .env 取 MQTT 凭据（不回显）
export CDCIM_MQTT_USERNAME="$(grep -E '^MQTT_USER=' .env | head -1 | cut -d= -f2)"
export CDCIM_MQTT_PASSWORD="$(grep -E '^MQTT_PASSWORD=' .env | head -1 | cut -d= -f2)"
printf '访问地址：%s\n' "$CDCIM_BASE_URL"

cd ..
step 6 "健康与冒烟"
# 捕获退出码再判：既保留 fail-fast，也能让 [SUMMARY] 记录到具体是哪一项失败
HC=0; "$PY" scripts/check_stack.py --mode all || HC=$?
[ "$HC" -eq 0 ] || fail "健康探测未全绿（见上方表格与 /readyz 的 checks）"

SM=0; "$PY" scripts/smoke_e2e.py --point-id 1001 || SM=$?   # 模拟器生成 1001~3000
[ "$SM" -eq 0 ] || fail "端到端冒烟失败（见上方判读表）"

if [ "$MODE" = "full" ]; then
  step 7 "断网补传（断链 ${DROP_SECONDS} 秒）"
  BACKFILL_ARGS=(--drop-seconds "$DROP_SECONDS")
  # 规模留空时用 verify_backfill 的默认值（2000 测点 / 300 设备，容量口径）
  if [ -n "$POINTS" ]; then BACKFILL_ARGS+=(--points "$POINTS"); fi
  # 把采集与计算两侧的容器日志实时并进本日志：对账只说「少了多少」，
  # queue_full_drop / tdengine_write_failed 才说明「丢在哪一段」。
  # 用 -m 限制匹配条数，避免刷屏把日志撑爆（正常情况一条都不会出现）。
  # 注意：收尾只 kill 这两个 tail，绝不能裸 `wait`——那会连 tee 一起等，脚本永远不退出。
  TAIL_PIDS=()
  if docker ps -q -f name=cdcim-collector | grep -q .; then
    docker logs -f --tail 0 cdcim-collector 2>&1 \
      | grep --line-buffered -m 200 -E '"level": "(warning|error)"|collector_stats' >>"$LOG" 2>&1 &
    TAIL_PIDS+=($!)
  fi
  if docker ps -q -f name=cdcim-stream | grep -q .; then
    docker logs -f --tail 0 cdcim-stream 2>&1 \
      | grep --line-buffered -m 100 -E 'tdengine_write_failed|batch_to_dlq|seek_back_failed|offset_commit_failed' >>"$LOG" 2>&1 &
    TAIL_PIDS+=($!)
  fi

  BF=0; "$PY" scripts/verify_backfill.py "${BACKFILL_ARGS[@]}" || BF=$?

  for pid in "${TAIL_PIDS[@]+"${TAIL_PIDS[@]}"}"; do
    kill "$pid" 2>/dev/null || true
  done
  # kill 的是管道末端的 grep；docker logs -f 只有下次写出时才收到 SIGPIPE，
  # 不主动收掉会残留到下一轮，往已归档的日志里继续追加。
  pkill -f "docker logs -f --tail 0 cdcim-" 2>/dev/null || true
  if [ "$BF" -ne 0 ]; then
    # 补传失败时把两侧的最近计数一起打出来：对账只说「少了多少」，
    # 而 queue_drop / publish_error 才说明「丢在哪一段」。
    # 2026-11-28 那次 45% 入库率如果当时就打印这段，就不用事后翻容器了。
    printf '\n==> 采集侧最近一次统计（queue_drop / publish_error / buffer_overflow）\n'
    docker logs --tail 400 cdcim-collector 2>&1 | grep '"collector_stats"' | tail -1 || true
    printf '\n==> 计算侧最近 10 条写库告警（tdengine_write_failed / dlq）\n'
    docker logs --tail 400 cdcim-stream 2>&1 | grep -E 'tdengine_write_failed|dlq|offset_commit_failed' | tail -10 || true
    fail "断网补传未达判据（见上方观测表与 [HINT]）"
  fi
else
  printf '\n[跳过] 断网补传。需要时执行：bash deploy/verify.sh full 1800\n'
fi

step 8 "完成"
printf '本次运行结束。日志已归档，无需从终端拷贝：\n'
printf '  %s\n' "$LOG_DIR/verify-latest.log"
printf '历史日志同目录（保留最近 15 份）。观测表数值仍需填 docs/05-实施/03-数据链路验证报告.md\n'
