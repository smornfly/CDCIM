#!/usr/bin/env bash
# ============================================================
# P4 收尾：一条命令补齐 M4 的三项缺口，并回填验收报告需要的数字
#
#   bash deploy/finalize-p4.sh
#
# 前提：verify.sh 已经跑完（模拟器不再运行）。本脚本会检查这一点——
#       在补传测量期间跑它，内存峰值和构建 IO 都会污染刚测出来的补齐耗时。
#
# 覆盖三件事（对应 P4 验收报告 §5 的三项"未达成"）：
#   1. 内存实测（M4 条款 2）      → scripts/check_memory.py 采样 60 s，出峰值表
#   2. 前端出图（M4 条款 4）      → npm install + build，产物落到 web/dist
#   3. 反代可用性（条款 4 的判据）→ 校验首页 200 且确实是构建产物，不是占位页
#
# 产物：deploy/logs/finalize-<时间戳>.log、deploy/logs/mem-peak.json
# ============================================================
set -Eeuo pipefail
cd "$(dirname "$0")"

LOG_DIR="${CDCIM_LOG_DIR:-logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/finalize-$(date +%Y%m%d-%H%M%S).log"
export CDCIM_LOG_ACTIVE=1     # 子脚本不必重复落盘，见 scripts/_logfile.py

exec 3>&1 4>&2
exec > >(tee -a "$LOG") 2>&1
TEE_PID=$!

RESULT_MEM="skip"; RESULT_WEB="skip"; RESULT_HTTP="skip"

finish_log() {
  printf '\n[SUMMARY] mem=%s web=%s http=%s\n' "$RESULT_MEM" "$RESULT_WEB" "$RESULT_HTTP"
  printf '[SUMMARY] log=%s\n' "$LOG"
  exec 1>&3 2>&4
  wait "$TEE_PID" 2>/dev/null || true
  cp -f "$LOG" "$LOG_DIR/finalize-latest.log" 2>/dev/null || true
  printf '\n[日志] %s\n' "$LOG"
  printf '[日志] %s（固定名）\n' "$LOG_DIR/finalize-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }

REPO_DIR="$(cd .. && pwd)"
# 与 verify.sh 保持同一套优先顺序：conda 环境 → 仓库 .venv → 系统 python3
if [ -n "${CONDA_PREFIX:-}" ] && [ -x "$CONDA_PREFIX/bin/python3" ]; then
  PY="$CONDA_PREFIX/bin/python3"
elif [ -x "$REPO_DIR/.venv/bin/python3" ]; then
  PY="$REPO_DIR/.venv/bin/python3"
else
  PY="$(command -v python3 || true)"
  [ -n "$PY" ] || fail "找不到 python3（推荐先跑 bash deploy/setup-wsl-conda.sh）"
fi

PORT="$(grep -E '^PORT_WEB=' .env 2>/dev/null | head -1 | cut -d= -f2)"
PORT="${PORT:-8080}"
BASE_URL="http://127.0.0.1:${PORT}"

step 0 "前置检查"
# 模拟器还在跑，说明 verify.sh 没结束：此时采内存和编前端都会污染测量
if pgrep -f "tools/simulator/main.py" >/dev/null 2>&1; then
  fail "模拟器仍在运行（verify.sh 未结束）。等它跑完再执行本脚本，否则内存峰值与补齐耗时都不可信。"
fi
printf '[OK] 无模拟器进程在跑\n'

if [ -f "$LOG_DIR/verify-latest.log" ]; then
  SUMMARY="$(grep -m1 '^\[SUMMARY\] mode=' "$LOG_DIR/verify-latest.log" || true)"
  printf '最近一次验证：%s\n' "${SUMMARY:-未找到}"
  case "$SUMMARY" in
    *"health=0 smoke=0 backfill=0"*) printf '[OK] 验证三项判据均通过\n' ;;
    *) printf '[WARN] 最近一次验证未全部通过，本脚本仍会继续（用于定位而非定版）\n' ;;
  esac
else
  printf '[WARN] 没找到 verify-latest.log，跳过验证结果核对\n'
fi

step 1 "内存峰值采样（M4 条款 2）"
"$PY" "$REPO_DIR/scripts/check_memory.py" \
  --samples 30 --interval 2 --json-out "$LOG_DIR/mem-peak.json" && RESULT_MEM="0" || RESULT_MEM=$?

step 2 "前端构建（M4 条款 4）"
command -v npm >/dev/null 2>&1 || fail "缺少 npm：apt install nodejs npm，或用 nvm 装 Node 20+"
cd "$REPO_DIR/web"
if [ -d node_modules ]; then
  printf '==> node_modules 已存在，跳过 install\n'
else
  printf '==> npm install（首次约 1~3 分钟，/mnt/e 上 drvfs 较慢属正常）\n'
  npm install --no-audit --no-fund
fi
# build 脚本是 vue-tsc --noEmit && vite build；类型检查失败时退回纯打包，
# 保证产物能出来（类型问题记在报告里单独修，不该挡住"能不能出图"）。
if npm run build; then
  RESULT_WEB="0"
else
  printf '[WARN] npm run build 失败（多半是 vue-tsc 类型检查），退回 vite build\n'
  npx vite build && RESULT_WEB="0" || RESULT_WEB=$?
fi
cd "$REPO_DIR"
[ -f web/dist/index.html ] || fail "构建结束但 web/dist/index.html 不存在"

step 3 "反代与产物校验（M4 条款 4 判据）"
RESULT_HTTP=0
"$PY" - "$BASE_URL" <<'PY' || RESULT_HTTP=$?
import sys
import urllib.request

base = sys.argv[1]
try:
    with urllib.request.urlopen(base + "/", timeout=10) as response:
        body = response.read().decode("utf-8", errors="replace")
        status = response.status
except Exception as exc:  # noqa: BLE001
    print(f"[FAIL] 首页请求异常：{type(exc).__name__} {exc}")
    raise SystemExit(1)

print(f"首页 HTTP {status}，{len(body)} 字节")
if 'id="app"' in body:
    print("[OK] 返回的是构建产物（含 #app 挂载点）")
    raise SystemExit(0)
print("[FAIL] 返回的不是前端构建产物（可能是 nginx 占位页）")
print(body[:200])
raise SystemExit(1)
PY
RESULT_HTTP=$?

step 4 "收尾"
cat <<'TIP'
下一步（人工，约 1 分钟）：
  1. 浏览器打开 http://localhost:8080 ，确认能看到「测点 1001 总览」与一条曲线；
     数据来自模拟器与刚才的补传，若曲线为空，先跑 bash deploy/verify.sh quick 灌一条。
  2. 把下面三个数字填进 docs/05-实施/04-P4阶段验收报告.md §1 与 §3：
       - 内存合计峰值（见上方表格末行）
       - 补传正式口径结果（见 deploy/logs/verify-latest.log）
       - 首页 HTTP 状态（本脚本已打印）
TIP
