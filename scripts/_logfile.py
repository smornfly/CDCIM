"""脚本输出实时落盘：所有验证脚本共用。

目的很直接——**不要让人再从终端拷日志**。任何脚本跑完，结果都在
``deploy/logs/<name>-<时间戳>.log``，同时刷新一份 ``<name>-latest.log``，
固定名直接读。

三条约束：
1. **实时**：每次 write 都 flush，长跑脚本（补传验证 40 min）可以边跑边看；
2. **完整**：stdout 与 stderr 都进同一个文件，失败路径也不缺（最容易漏的就是它）；
3. **不嵌套**：被 ``verify.sh`` 调起的子脚本会继承 ``CDCIM_LOG_ACTIVE``，
   不再各自建文件——否则一次验证产出十几个碎片日志，反而难找。

用法（脚本 main() 的第一行）::

    from _logfile import start_log
    start_log("verify-replay-path")
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_ENV_ACTIVE = "CDCIM_LOG_ACTIVE"
_ENV_DIR = "CDCIM_LOG_DIR"
KEEP = 15          # 每个脚本保留最近多少份


class _Tee:
    """把写入同时送到原始终端与日志文件；每次都 flush，保证实时可见。"""

    def __init__(self, stream: object, handle: object) -> None:
        self._stream = stream
        self._handle = handle

    def write(self, data: str) -> int:
        for target in (self._stream, self._handle):
            try:
                target.write(data)      # type: ignore[attr-defined]
                target.flush()          # type: ignore[attr-defined]
            except Exception:           # noqa: BLE001 - 日志失败不能影响主流程
                pass
        return len(data)

    def flush(self) -> None:
        for target in (self._stream, self._handle):
            try:
                target.flush()          # type: ignore[attr-defined]
            except Exception:           # noqa: BLE001
                pass

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise OSError("tee stream has no fileno")


def start_log(name: str, log_dir: Path | None = None) -> Path | None:
    """开始把 stdout/stderr 落盘。返回日志路径；父进程已接管时返回 None。"""
    if os.environ.get(_ENV_ACTIVE):
        return None

    directory = Path(os.environ.get(_ENV_DIR) or log_dir or REPO_ROOT / "deploy" / "logs")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    handle = path.open("w", encoding="utf-8", newline="\n")

    sys.stdout = _Tee(sys.__stdout__, handle)   # type: ignore[assignment]
    sys.stderr = _Tee(sys.__stderr__, handle)   # type: ignore[assignment]
    os.environ[_ENV_ACTIVE] = "1"

    latest = directory / f"{name}-latest.log"

    def _finish() -> None:
        try:
            handle.flush()
            handle.close()
        except Exception:               # noqa: BLE001
            pass
        # /mnt/e 是 drvfs，不支持软链接，直接复制一份固定名
        try:
            shutil.copyfile(path, latest)
        except Exception:               # noqa: BLE001
            pass
        try:
            olds = sorted(directory.glob(f"{name}-2*.log"))
            for stale in olds[:-KEEP]:
                stale.unlink(missing_ok=True)
        except Exception:               # noqa: BLE001
            pass
        # 直接写原始 stdout：此时 handle 已关闭，走 tee 会静默失败
        print(f"\n[日志] {path}", file=sys.__stdout__)
        print(f"[日志] {latest}（固定名，直接读这一份即可）", file=sys.__stdout__)

    atexit.register(_finish)
    print(f"[日志] 本次输出实时写入 {path}")
    return path
