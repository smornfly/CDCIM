#!/usr/bin/env bash
# ============================================================
# CDCIM WSL 环境一次性配置
#   Miniconda + 清华源 + 让 conda base 成为唯一解释器
#
#   bash deploy/setup-wsl-conda.sh              # 默认删除 .venv
#   bash deploy/setup-wsl-conda.sh --keep-venv  # 保留 .venv（verify.sh 仍会优先用它）
#
# 做的事：
#   1. 装 Miniconda 到 ~/miniconda3（ext4，不装 /mnt/e —— drvfs 上权限与性能都不对）
#   2. ~/.condarc 指向清华 Anaconda 镜像；pip 指向清华 PyPI
#   3. base 锁 Python 3.12（与已验证的 .venv 3.12.3 对齐）
#   4. pip 装项目依赖（含 dev 与 paho）
#   5. 验证依赖齐全 + pytest 通过，**验证通过之后**才删 .venv
#      —— 万一镜像装不上，旧 venv 还在，不会把自己搞成没解释器可用
#
# 幂等：重复执行只重写镜像配置、补齐依赖，不会重装 Miniconda。
# 日志：deploy/logs/setup-conda-<时间戳>.log，同时刷新 setup-conda-latest.log。
# ============================================================
set -Eeuo pipefail

KEEP_VENV=0
if [ "${1:-}" = "--keep-venv" ]; then KEEP_VENV=1; fi

cd "$(dirname "$0")/.."
REPO="$(pwd)"

LOG_DIR="${CDCIM_LOG_DIR:-deploy/logs}"
mkdir -p "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
LOG="$LOG_DIR/setup-conda-$(date +%Y%m%d-%H%M%S).log"

exec 3>&1 4>&2
exec > >(tee -a "$LOG") 2>&1
TEE_PID=$!
# 子脚本（pip/pytest 不涉及）与后续 python 都不再各自落盘
export CDCIM_LOG_ACTIVE=1

SUMMARY="step=start"
finish_log() {
  local code=$?
  exec 1>&3 2>&4
  wait "$TEE_PID" 2>/dev/null || true
  cp -f "$LOG" "$LOG_DIR/setup-conda-latest.log" 2>/dev/null || true
  printf '\n[SUMMARY] %s exit=%s\n' "$SUMMARY" "$code"
  printf '[日志] %s\n' "$LOG"
  printf '[日志] %s（固定名，直接读这一份即可）\n' "$LOG_DIR/setup-conda-latest.log"
}
trap finish_log EXIT

step() { printf '\n===== %s =====\n' "$1"; }
die()  { printf '\n[FAIL] %s\n' "$1" >&2; SUMMARY="step=failed"; exit 1; }

MIRROR_CONDA="https://mirrors.tuna.tsinghua.edu.cn/anaconda"
MIRROR_PYPI="https://pypi.tuna.tsinghua.edu.cn/simple"
INSTALL_DIR="$HOME/miniconda3"

step "0 环境检查"
printf '仓库：%s\n' "$REPO"
if grep -qi microsoft /proc/version 2>/dev/null; then
  printf '[OK] 运行在 WSL\n'
else
  printf '[WARN] 这不是 WSL（/proc/version 无 Microsoft 字样），脚本仍可执行，但预期环境是 WSL\n'
fi
case "$REPO" in
  /mnt/*) printf '[OK] 仓库在 %s（Miniconda 会装到 %s，不在 drvfs 上）\n' "$REPO" "$INSTALL_DIR" ;;
esac
if env | grep -qiE '^(http|https|all)_proxy='; then
  printf '[WARN] 检测到代理环境变量，镜像走直连才快；如卡住先 unset HTTP_PROXY HTTPS_PROXY ALL_PROXY\n'
  env | grep -iE '^(http|https|all)_proxy=' | sed 's/^/       /'
fi
SUDO=""
if [ "$(id -u)" -ne 0 ]; then SUDO="sudo"; fi

step "1 安装 Miniconda（清华镜像）"
if [ -x "$INSTALL_DIR/bin/conda" ]; then
  printf '[跳过] %s 已存在：%s\n' "$INSTALL_DIR" "$("$INSTALL_DIR/bin/conda" --version)"
else
  command -v wget >/dev/null 2>&1 || $SUDO apt-get install -y wget >/dev/null
  urls=(
    "$MIRROR_CONDA/miniconda/Miniconda3-latest-Linux-x86_64.sh"
    "https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh"
  )
  ok=0
  for u in "${urls[@]}"; do
    printf '下载：%s（约 220 MB，静默下载）\n' "$u"
    if wget -q -O /tmp/miniconda.sh "$u"; then ok=1; break; fi
    printf '[WARN] 该源失败，换下一个\n'
  done
  [ "$ok" -eq 1 ] || die "Miniconda 安装包下载失败（镜像与官方源都不可达）"
  bash /tmp/miniconda.sh -b -p "$INSTALL_DIR" >/dev/null
  rm -f /tmp/miniconda.sh
  printf '[OK] 已安装到 %s\n' "$INSTALL_DIR"
fi

step "2 接入 bash（conda init，之后新终端自动进 base）"
"$INSTALL_DIR/bin/conda" init bash >/dev/null
# shellcheck disable=SC1091
eval "$("$INSTALL_DIR/bin/conda" shell.bash hook)"
conda activate base
printf '[OK] 当前解释器：%s\n' "$(command -v python)"

# conda ≥24.11 对官方 defaults 频道有 TOS 校验；本脚本已把 default_channels
# 指到镜像，通常不会触发，但先接受一次可避免交互式卡住（老版本无 tos 子命令，忽略即可）。
yes | conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main >/dev/null 2>&1 || true
yes | conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r >/dev/null 2>&1 || true

step "3 配置清华镜像（conda + pip）"
cat > "$HOME/.condarc" <<YAML
channels:
  - defaults
default_channels:
  - $MIRROR_CONDA/pkgs/main
  - $MIRROR_CONDA/pkgs/r
custom_channels:
  conda-forge: $MIRROR_CONDA/cloud
  pytorch: $MIRROR_CONDA/cloud
show_channel_urls: true
YAML
printf '[OK] ~/.condarc 已写入\n'
printf '     %s\n' "$(conda config --show default_channels | tr '\n' ' ')"
python -m pip config set global.index-url "$MIRROR_PYPI" >/dev/null
python -m pip config set global.trusted-host "pypi.tuna.tsinghua.edu.cn" >/dev/null
printf '[OK] pip 默认源：%s\n' "$(python -m pip config get global.index-url)"

step "4 base 锁 Python 3.12"
# 与已验证的 .venv（3.12.3）对齐，避免 3.13 上某些轮子缺位
if python -c 'import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)'; then
  printf '[跳过] base 已是 Python 3.12\n'
else
  conda install -y -n base "python=3.12" || die "base 安装 Python 3.12 失败（检查 ~/.condarc 与网络）"
  hash -r
  printf '[OK] 现在：%s\n' "$(python -V 2>&1)"
fi

step "5 安装项目依赖"
python -m pip install --upgrade pip >/dev/null
python -m pip install -e ".[dev]" "paho-mqtt>=2.0"
printf '[OK] 依赖安装完成\n'

step "6 验证依赖与测试"
if ! python - <<'PY'
import importlib, sys
print("解释器：", sys.executable)
print("版本    ：", sys.version.split()[0])
need = ["paho.mqtt.client", "fastapi", "uvicorn", "aiokafka", "taosrest",
        "asyncpg", "redis", "orjson", "structlog", "pydantic",
        "pytest", "pytest_asyncio"]
missing = []
for mod in need:
    try:
        importlib.import_module(mod)
    except Exception as exc:
        missing.append(f"{mod}({type(exc).__name__})")
if missing:
    print("缺失：" + ", ".join(missing)); raise SystemExit(1)
print("依赖齐全：12/12")
PY
then
  die "依赖验证未通过，**未删除 .venv**，旧环境仍可用"
fi

# set -e 下不能写 `pytest | tail; [ $? ]`——管道失败会先让脚本退出
if python -m pytest -q >/tmp/cdcim-pytest.log 2>&1; then
  tail -3 /tmp/cdcim-pytest.log
else
  tail -30 /tmp/cdcim-pytest.log
  die "pytest 未全通过，**未删除 .venv**，请先看上面的失败用例"
fi

step "7 删除 .venv（base 已验证可用）"
if [ "$KEEP_VENV" -eq 1 ]; then
  printf '[跳过] 指定了 --keep-venv。注意 verify.sh 会优先用 .venv/bin/python3\n'
elif [ -d "$REPO/.venv" ]; then
  printf '删除 %s/.venv（构建产物，可用 python3 -m venv .venv 重建）\n' "$REPO"
  rm -rf "$REPO/.venv"
  printf '[OK] 已删除\n'
else
  printf '[跳过] 没有 .venv\n'
fi

step "8 收尾核对"
printf 'python  -> %s\n' "$(command -v python)"
printf 'python3 -> %s\n' "$(command -v python3)"
printf '版本    -> %s\n' "$(python -V 2>&1)"
printf 'CONDA_DEFAULT_ENV -> %s\n' "${CONDA_DEFAULT_ENV:-<未设置>}"
SUMMARY="step=done python=$(python -V 2>&1 | awk '{print $2}') venv=$([ -d "$REPO/.venv" ] && echo kept || echo removed)"
printf '\n下一步（新终端里执行，提示符应显示 (base)）：\n'
printf '  bash deploy/verify.sh quick\n'
