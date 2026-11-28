#!/usr/bin/env python3
"""容器内存峰值采样：补 M4 验收条款 2「单机内存占用实测 ≤ 8 GB」。

`docker stats --no-stream` 只给瞬时值，而验收要的是**峰值**——容器 OOM 从来不是
被平均值触发的。本脚本按固定间隔连续采样，取每个容器 used 的最大值，再与
compose 里声明的 mem_limit 对比，最后汇总与整机配额对比。

用法：
    python3 scripts/check_memory.py                  # 采样 60 秒（30 次 × 2 s）
    python3 scripts/check_memory.py --samples 90     # 采样 3 分钟，用于补传等长时负载
    python3 scripts/check_memory.py --limit-gb 8 --json-out .simulator/mem.json

判据（来自 M4 与物理视图 §5）：
    1. 合计峰值 ≤ 8 GB（容器配额上限，宿主机给 WSL 的额度）；
    2. 单容器峰值不得超过自身 mem_limit（超了会被 OOM killer 干掉）；
    3. 任一容器峰值 > 上限 90% 时给出告警——余量不足，压测时容易踩线。
"""

from __future__ import annotations

from _logfile import start_log

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import info, print_table, warn  # noqa: E402

#: docker stats 的单位后缀 → MiB 倍率
_UNITS = {
    "B": 1 / 1024 / 1024,
    "KiB": 1 / 1024,
    "MiB": 1.0,
    "GiB": 1024.0,
    "TiB": 1024.0 * 1024,
}


def parse_size(text: str) -> float:
    """``"123.4MiB"`` → 123.4（单位 MiB）。解析失败返回 0，不抛异常。"""
    value = text.strip()
    for suffix in ("KiB", "MiB", "GiB", "TiB", "B"):
        if value.endswith(suffix):
            try:
                return float(value[: -len(suffix)]) * _UNITS[suffix]
            except ValueError:
                return 0.0
    return 0.0


def sample() -> dict[str, dict[str, float]]:
    """取一次快照：容器名 → {used, limit, cpu}（单位 MiB / %）。"""
    out = subprocess.check_output(
        [
            "docker", "stats", "--no-stream", "--no-trunc",
            "--format", "{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}",
        ],
        text=True,
        encoding="utf-8",
    )
    result: dict[str, dict[str, float]] = {}
    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        name, usage, cpu = parts
        used_text, _, limit_text = usage.partition("/")
        result[name] = {
            "used": parse_size(used_text),
            "limit": parse_size(limit_text) if limit_text else 0.0,
            "cpu": float(cpu.strip().rstrip("%") or 0),
        }
    return result


def main(argv: list[str] | None = None) -> int:
    start_log("check-memory")
    parser = argparse.ArgumentParser(description="CDCIM 容器内存峰值采样（M4 条款 2）")
    parser.add_argument("--samples", type=int, default=30, help="采样次数，默认 30")
    parser.add_argument("--interval", type=float, default=2.0, help="采样间隔秒，默认 2")
    parser.add_argument("--limit-gb", type=float, default=8.0, help="整机配额 GB，默认 8")
    parser.add_argument("--json-out", default="", help="结果写入 JSON")
    args = parser.parse_args(argv)

    try:
        subprocess.run(["docker", "info"], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("[FAIL] docker 不可用：确认 daemon 已启动、当前 shell 能执行 docker", file=sys.stderr)
        return 2

    info(f"开始采样：{args.samples} 次 × {args.interval:.1f}s "
         f"（约 {args.samples * args.interval / 60:.1f} 分钟）")

    peaks: dict[str, dict[str, float]] = {}
    for index in range(args.samples):
        snapshot = sample()
        if not snapshot:
            print("[FAIL] docker stats 无输出：容器是否在运行？", file=sys.stderr)
            return 2
        for name, item in snapshot.items():
            slot = peaks.setdefault(name, {"used": 0.0, "limit": item["limit"], "cpu": 0.0})
            slot["used"] = max(slot["used"], item["used"])
            slot["cpu"] = max(slot["cpu"], item["cpu"])
            if item["limit"]:
                slot["limit"] = item["limit"]
        if (index + 1) % 10 == 0:
            info(f"  已采样 {index + 1}/{args.samples}")
        if index + 1 < args.samples:
            time.sleep(args.interval)

    rows = []
    total_peak = 0.0
    total_limit = 0.0
    over_limit: list[str] = []
    tight: list[str] = []
    for name, item in sorted(peaks.items(), key=lambda kv: kv[1]["used"], reverse=True):
        used, limit = item["used"], item["limit"]
        total_peak += used
        total_limit += limit
        ratio = used / limit * 100 if limit else 0.0
        if limit and used > limit:
            over_limit.append(name)
        elif limit and ratio > 90:
            tight.append(name)
        rows.append([
            name,
            f"{limit:.0f} MB",
            f"{used:.1f} MB",
            f"{ratio:.1f}%",
            f"{item['cpu']:.1f}%",
        ])

    print_table(["容器", "mem_limit", "峰值", "峰值/上限", "CPU 峰值"], rows)
    info(f"合计峰值 {total_peak:.0f} MB / 声明上限合计 {total_limit:.0f} MB；"
         f"整机配额 {args.limit_gb * 1024:.0f} MB")

    verdict = 0
    if over_limit:
        print(f"[FAIL] 以下容器峰值超过 mem_limit（会被 OOM killer 终止）：{', '.join(over_limit)}",
              file=sys.stderr)
        verdict = 1
    if tight:
        warn(f"以下容器峰值已超上限 90%，余量不足：{', '.join(tight)}",
             "压测或补传洪峰时容易踩线，考虑调大 mem_limit 或降低批大小")
    if total_peak > args.limit_gb * 1024:
        print(f"[FAIL] 合计峰值 {total_peak:.0f} MB 超过配额 {args.limit_gb * 1024:.0f} MB",
              file=sys.stderr)
        verdict = 1

    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps({
            "samples": args.samples,
            "interval_s": args.interval,
            "limit_gb": args.limit_gb,
            "total_peak_mb": round(total_peak, 1),
            "containers": {
                name: {"peak_mb": round(v["used"], 1), "limit_mb": round(v["limit"], 1),
                       "cpu_peak_pct": round(v["cpu"], 1)}
                for name, v in peaks.items()
            },
            "over_limit": over_limit,
            "over_90pct": tight,
            "pass": verdict == 0,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        info(f"结果已写入 {args.json_out}")

    print()
    if verdict == 0:
        info(f"PASS：合计峰值 {total_peak:.0f} MB ≤ {args.limit_gb * 1024:.0f} MB，"
             f"且无容器越过自身上限。")
        return 0
    return verdict


if __name__ == "__main__":
    sys.exit(main())
