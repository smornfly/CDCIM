#!/usr/bin/env python3
"""断链缓存与断点补传验证（FR-M1-06）。

流程：健康探测 → 启动模拟器断链模式 → 断链期间数据落盘 → 恢复补传 →
轮询历史接口逐条核对「补齐条数」与「时间戳偏差」。

判据（FR-M1-06）：丢失条数 = 0，补传时间戳与原始采集时刻偏差 = 0。
正式口径是单机房 30 min / 约 43 万条；演练可用 --drop-seconds 缩短，
但缩短后的结果**不能**作为 FR-M1-06 的验收结论，报告里必须写明实际时长。

对账抽样说明：只查一个测点会给出误导性结论——上游按比例丢样本时，
单点也只会显示「缺一半」，看不出是全局问题。默认抽 5 个测点，
并据各点丢失率是否一致，区分「系统性按比例丢弃」与「个别测点/子表问题」。
"""

from __future__ import annotations

from _logfile import start_log

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from _common import (
    add_common_args,
    bearer_headers,
    die,
    get_json,
    http_request,
    info,
    obtain_token,
    iso_from_ms,
    parse_iso_ms,
    print_table,
    require_base_url,
    warn,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SIMULATOR = REPO_ROOT / "tools" / "simulator" / "main.py"


def load_manifest(path: Path) -> tuple[dict[int, list[int]], int]:
    """返回 ({point_id: 去重时间戳列表}, 清单总行数)。

    总行数用于在报告里区分两种口径：「本次共落盘多少条」与「抽样测点各有多少条」——
    判据对抽样点逐条比对，但前者决定这次验收的规模是否够。
    """
    if not path.is_file():
        die(f"找不到清单文件 {path}",
            "先跑模拟器断链模式并带 --manifest，或去掉 --skip-run 让本脚本自行发起")
    buckets: dict[int, set[int]] = {}
    total = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            total += 1
            record = json.loads(line)
            value = parse_iso_ms(str(record.get("ts", "")))
            if value is None:
                continue
            buckets.setdefault(int(record.get("point_id", 0)), set()).add(value)
    return {pid: sorted(values) for pid, values in buckets.items()}, total


def pick_points(by_point: dict[int, list[int]], wanted: int, must: int) -> list[int]:
    """在清单覆盖的测点里等距抽样；must 指定的测点必含（默认 1001 快变点）。"""
    all_points = sorted(by_point)
    if wanted >= len(all_points):
        return all_points
    step = len(all_points) / wanted
    chosen = {all_points[min(len(all_points) - 1, int(i * step))] for i in range(wanted)}
    if must in by_point:
        chosen.add(must)
    return sorted(chosen)


def fetch_series(base_url: str, api_prefix: str, point_id: int,
                 start_ms: int, end_ms: int, timeout: float,
                 token: str = "") -> tuple[set[int], str]:
    # 对齐 P4 已实现的 /history（/series 属 P5 接口，现返回 501）
    path = f"{api_prefix}/points/{point_id}/history"
    result = http_request(base_url, path, timeout, params={
        "from": iso_from_ms(start_ms - 60_000),
        "to": iso_from_ms(end_ms + 60_000),
        "interval": "raw",
    }, headers=bearer_headers(token))
    if result.error:
        return set(), result.error
    if not result.ok:
        return set(), f"HTTP {result.status}"
    body = result.body
    if not isinstance(body, dict):
        return set(), "响应不是 JSON 对象"
    items = body.get("points")
    seen = {value for value in (parse_iso_ms(str(item.get("ts", "")))
                                for item in (items if isinstance(items, list) else []))
            if value is not None}
    return seen, "history/raw"


def wait_for_backfill(base_url: str, api_prefix: str, targets: dict[int, list[int]],
                      wait_seconds: float, timeout: float, token: str = "",
                      stall_seconds: float = 150.0,
                      ) -> tuple[dict[int, set[int]], str, int, str]:
    """轮询直到补齐。

    加「停滞检测」是刻意的：失败分两种，一种是慢（在补，只是没补完），
    一种是根本不再增长（上游按比例丢、或补传没发出）。后者若也等满 900 s，
    只是把一次 40 分钟的验证拖成 55 分钟。默认 150 s 无新增命中即判停滞并提前返回。
    """
    total_expected = sum(len(v) for v in targets.values())
    window_start = min(min(v) for v in targets.values())
    window_end = max(max(v) for v in targets.values())
    deadline = time.monotonic() + wait_seconds
    seen_by_point: dict[int, set[int]] = {}
    last_route = "unknown"
    attempts = 0
    last_present = -1
    last_progress = time.monotonic()
    while True:
        attempts += 1
        present = 0
        for point_id, expected in targets.items():
            seen, route = fetch_series(base_url, api_prefix, point_id,
                                       window_start, window_end, timeout, token)
            last_route = route
            seen_by_point[point_id] = seen
            present += sum(1 for ts in expected if ts in seen)
        now = time.monotonic()
        if present > last_present:
            last_present = present
            last_progress = now
        stall_for = now - last_progress
        print(f"[poll] 第 {attempts} 次：抽样 {len(targets)} 点，应补 {total_expected}，"
              f"已见 {present}，停滞 {stall_for:.0f}s，route={last_route}", flush=True)
        if present >= total_expected:
            return seen_by_point, last_route, attempts, "done"
        if now >= deadline:
            return seen_by_point, last_route, attempts, "timeout"
        if stall_for >= stall_seconds and attempts >= 3:
            return seen_by_point, last_route, attempts, "stalled"
        time.sleep(5.0)


def diagnose(sample_rows: list[list[Any]]) -> tuple[str, str]:
    """按各抽样点的入库率给出方向性判断，避免「单点缺一半」被当成局部数据问题。

    关键在于比较「丢失率的离散度」而不是单点数值：上游按比例丢弃时，
    各点的入库率会集中在同一水平附近（本项目的实测是 35%~50%）；
    真正的局部故障（某子表写不进、某测点未建表）则表现为少数点接近 0、其余接近 100%。
    """
    rates = [row[4] for row in sample_rows if isinstance(row[4], float)]
    if not rates:
        return "无法判定", "抽样点没有任何数据返回，先确认接口与鉴权"
    low, high = min(rates), max(rates)
    mean = sum(rates) / len(rates)
    if low >= 0.99:
        return "通过", "各抽样点全部补齐"
    if high - low <= 0.25:
        if mean < 0.2:
            return ("系统性全丢",
                    "所有抽样点几乎全缺：查采集器是否在跑、订阅模式是否匹配、补传是否根本没发出")
        return ("系统性按比例丢弃",
                f"各抽样点入库率集中在 {low:.0%}~{high:.0%}（均值 {mean:.0%}），丢失率接近——"
                "不是子表或 SQL 问题，而是上游按比例丢弃。先查 cdcim-collector 的 "
                "queue_full_drop 与 kafka_send_failed 计数，再看 Kafka 生产速率是否低于 MQTT 灌入速率")
    return ("个别测点缺失",
            f"入库率从 {low:.0%} 到 {high:.0%} 差异明显，指向子表创建、分区键或写库失败的局部问题")


def main(argv: list[str] | None = None) -> int:
    start_log("verify-backfill")
    parser = argparse.ArgumentParser(description="CDCIM 断链缓存与断点补传验证")
    add_common_args(parser)
    parser.add_argument("--point-id", type=int, default=1001,
                        help="必查测点，默认 1001（快变点）")
    parser.add_argument("--check-points", type=int, default=5,
                        help="抽样核对多少个测点，默认 5；1 表示只看 --point-id")
    parser.add_argument("--devices", "--device-id", dest="devices", type=int, default=300,
                        help="模拟设备数，默认 300（容量口径）")
    parser.add_argument("--points", type=int, default=2000,
                        help="模拟器生成测点数，默认 2000（容量口径；冒烟可传 20）")
    parser.add_argument("--warmup", type=float, default=10.0, help="断链前正常运行秒数，默认 10")
    parser.add_argument("--drop-seconds", type=float, default=1800.0,
                        help="断链时长，默认 1800（FR-M1-06 官方口径）")
    parser.add_argument("--replay-rate", type=float, default=480.0, help="补传速率 msg/s")
    parser.add_argument("--duration", type=float, default=0.0,
                        help="模拟器总时长；0 表示 warmup + drop-seconds + 60")
    parser.add_argument("--replay-grace", type=float, default=900.0,
                        help="补传线程收尾宽限秒，默认 900；须 ≥ 落盘条数 ÷ 补传速率")
    parser.add_argument("--extra-timeout", type=float, default=180.0,
                        help="除时长与宽限外，再给模拟器多少秒余量（启动/落盘/退出），默认 180")
    parser.add_argument("--backfill-wait", type=float, default=900.0,
                        help="恢复后等待补齐的秒数，默认 900（与 FR-M1-06 的 15 min 判据一致）")
    parser.add_argument("--stall-timeout", type=float, default=150.0,
                        help="连续多少秒无新增命中即判停滞并提前结束，默认 150；设 0 关闭")
    parser.add_argument("--manifest", default=str(REPO_ROOT / ".simulator" / "backfill-manifest.jsonl"))
    parser.add_argument("--stats", default=str(REPO_ROOT / ".simulator" / "backfill-stats.json"))
    parser.add_argument("--skip-run", action="store_true", help="不发起模拟器，只核对已有 manifest")
    parser.add_argument("--api-prefix", default="/api/v1")
    parser.add_argument("--json-out", default="", help="核对结果写入 JSON")
    args = parser.parse_args(argv)

    base_url = require_base_url(args.base_url)
    manifest_path = Path(args.manifest)
    stats_path = Path(args.stats)
    simulation_seconds = args.duration or (args.warmup + args.drop_seconds + 60.0)

    token = obtain_token(base_url, args.timeout)
    health = get_json(base_url, "/healthz", args.timeout)
    if health.error or not health.ok:
        die("服务不可达或 /healthz 不健康，补传验证无法进行。",
            f"{health.error or f'HTTP {health.status}'}；先跑 scripts/check_stack.py，"
            "并确认 api-service 与采集侧、总线、时序库均可达")

    if not args.skip_run:
        if not SIMULATOR.is_file():
            die(f"找不到模拟器 {SIMULATOR}")
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        command = [
            sys.executable, str(SIMULATOR),
            "--devices", str(max(1, args.devices)),
            "--points", str(max(1, args.points)),
            "--fault", "drop",
            "--drop-after", str(args.warmup),
            "--drop-seconds", str(args.drop_seconds),
            "--replay-rate", str(args.replay_rate),
            "--duration", str(int(simulation_seconds)),
            "--replay-grace", str(args.replay_grace),
            "--manifest", str(manifest_path),
            "--stats-out", str(stats_path),
        ]
        info("执行：" + " ".join(command))
        if args.drop_seconds > 300:
            warn(f"断链 {args.drop_seconds:.0f}s，本次运行较长。",
                 "演练可先用 --drop-seconds 120 --backfill-wait 120；正式结论必须用 1800")
        # 超时必须覆盖「主循环时长 + 补传收尾宽限 + 启动/落盘开销」。
        # 只写 simulation_seconds + 300 会在正式口径下必挂：24 万条按 371 条/秒要补 647 s，
        # 这段时间发生在 duration 之后，实测会以 subprocess.TimeoutExpired 中断整个验收。
        timeout_s = simulation_seconds + args.replay_grace + args.extra_timeout
        info(f"模拟器超时上限 {timeout_s:.0f}s（时长 {simulation_seconds:.0f} + 宽限 "
             f"{args.replay_grace:.0f} + 余量 {args.extra_timeout:.0f}）")
        try:
            completed = subprocess.run(command, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            die(f"模拟器 {timeout_s:.0f}s 未退出，补传很可能未完成。",
                "按「落盘条数 ÷ 实测补传速率」核算所需时间，调大 --replay-grace 与 --extra-timeout；"
                "或先用 --drop-seconds 300 验证通路，再上正式口径")
        if completed.returncode != 0:
            die(f"模拟器退出码 {completed.returncode}", "查看上方的模拟器输出定位失败原因")

    by_point, manifest_total = load_manifest(manifest_path)
    if not by_point:
        die(f"清单 {manifest_path} 里没有可用记录。")

    targets = {pid: by_point[pid] for pid in pick_points(by_point, args.check_points, args.point_id)}
    info(f"清单口径：断链期间共落盘 {manifest_total} 条，覆盖 {len(by_point)} 个测点；"
         f"抽样核对 {len(targets)} 个：{sorted(targets)}")

    seen_by_point, route, attempts, stop_reason = wait_for_backfill(
        base_url, args.api_prefix, targets, args.backfill_wait, args.timeout, token,
        args.stall_timeout if args.stall_timeout > 0 else float("inf"),
    )
    if stop_reason == "stalled":
        warn(f"连续 {args.stall_timeout:.0f}s 没有新增命中，判定停滞并提前结束（未等满 "
             f"{args.backfill_wait:.0f}s）。",
             "停滞意味着「不是慢，而是不再增长」：查采集器 queue_full_drop 与 Kafka 生产速率，"
             "别去调大等待时间")

    sample_rows: list[list[Any]] = []
    missing_all: list[int] = []
    # 只有「精确命中」才谈得上偏差为 0；缺失样本到最近邻的距离只用于判断
    # 数据是成段空洞还是均匀散布，不能当作「时间戳被改动」的证据。
    nearest_all: list[int] = []
    for point_id, expected in targets.items():
        seen = seen_by_point.get(point_id, set())
        missing = [ts for ts in expected if ts not in seen]
        for ts in missing:
            if seen:
                nearest_all.append(min(abs(server_ts - ts) for server_ts in seen))
        missing_all.extend(missing)
        rate = (len(expected) - len(missing)) / len(expected) if expected else 0.0
        sample_rows.append([str(point_id), len(expected),
                            len(expected) - len(missing), len(missing), rate])

    # 缺失为 0 时全部时间戳都精确命中，偏差必然为 0；缺失不为 0 时偏差无意义。
    max_offset = 0 if not missing_all else -1
    nearest_max = max(nearest_all) if nearest_all else 0
    verdict, advice = diagnose(sample_rows)

    stats_body: dict[str, Any] = {}
    if stats_path.is_file():
        stats_body = json.loads(stats_path.read_text(encoding="utf-8"))

    print()
    print_table(["测点", "应补", "已补齐", "缺失", "入库率"],
                [[r[0], str(r[1]), str(r[2]), str(r[3]), f"{r[4]:.0%}"] for r in sample_rows])
    print_table(["项", "结果"], [
        ["断链时长(s)", f"{args.drop_seconds:.0f}"],
        ["模拟规模（设备/测点）", f"{args.devices}/{args.points}"],
        ["断链期间落盘(条)", f"{manifest_total}"],
        ["抽样测点数", f"{len(targets)}"],
        ["抽样应补/已补/缺失", f"{sum(r[1] for r in sample_rows)}/"
                              f"{sum(r[2] for r in sample_rows)}/{len(missing_all)}"],
        ["时间戳精确命中偏差(ms)", "0（全部精确命中）" if not missing_all else "不适用（存在缺失）"],
        ["缺失样本最近邻距离(最大,ms)", str(nearest_max)],
        ["丢失形态", verdict],
        ["查询路由", route],
        ["轮询次数", str(attempts)],
        ["结束原因", {"done": "补齐完成", "timeout": "等待超时", "stalled": "停滞提前判定"}[stop_reason]],
        ["模拟器 online/replay/dropped",
         f"{stats_body.get('online_sent', 'N/A')}/{stats_body.get('replay_sent', 'N/A')}/"
         f"{stats_body.get('dropped', 'N/A')}"],
    ])

    # 口径核对：补传条数应当等于本次落盘条数。多出来说明队列文件里混进了别的会话，
    # 少说明补传没跑完或有记录被跳过——两种情况都不能拿去当验收结论。
    replayed = stats_body.get("replay_sent")
    replay_clean = not isinstance(replayed, int) or replayed == manifest_total
    if not replay_clean:
        warn(f"补传 {replayed} 条 ≠ 本次落盘 {manifest_total} 条，队列口径不干净。",
             "确认 .simulator/edge-queue.jsonl 未被历史会话累积（模拟器默认已截断，"
             "若手工加过 --queue-append 请删掉该文件后重跑）")

    if not route.endswith("/raw"):
        warn(f"查询路由为 {route}，接口做了降采样，逐条时间戳对账可能失真。",
             "缩短窗口或提高 max_points；若 180 天区间被迫降采样，属接口 Q-2 的既定行为")

    passed = (not missing_all and stats_body.get("dropped", 0) == 0 and replay_clean)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump({
                "base_url": base_url,
                "points": sorted(targets),
                "devices": args.devices,
                "points_simulated": args.points,
                "drop_seconds": args.drop_seconds,
                "manifest_total": manifest_total,
                "expected": sum(r[1] for r in sample_rows),
                "missing": len(missing_all),
                "max_offset_ms": max_offset,
                "nearest_gap_max_ms": nearest_max,
                "loss_shape": verdict,
                "per_point": [
                    {"point_id": int(r[0]), "expected": r[1], "missing": r[3],
                     "ingest_rate": round(r[4], 4)} for r in sample_rows
                ],
                "route": route,
                "stop_reason": stop_reason,
                "simulator": stats_body,
                "pass": passed,
            }, handle, ensure_ascii=False, indent=2)
        info(f"核对结果已写入 {args.json_out}")

    print()
    if passed:
        info("PASS：抽样测点全部补齐、时间戳偏差 0、队列无丢弃。")
        return 0
    print("[FAIL] 未满足 FR-M1-06 判据。", file=sys.stderr)
    print(f"  - 丢失形态：{verdict}", file=sys.stderr)
    print(f"  - {advice}", file=sys.stderr)
    if missing_all:
        print(f"  - 抽样缺 {len(missing_all)} 条；首条 {iso_from_ms(min(missing_all))}",
              file=sys.stderr)
    if missing_all and nearest_all:
        print(f"  - 缺失样本到最近已存样本的最大距离 {nearest_max} ms", file=sys.stderr)
    if stats_body.get("dropped", 0):
        print(f"  - 模拟器队列丢弃 {stats_body.get('dropped')} 条，检查 --queue-quota-mb",
              file=sys.stderr)
    print("[HINT] 判定顺序：① 各点丢失率是否接近（接近=上游按比例丢，查采集器队列与 Kafka 生产速率）"
          " ② 补传条数是否等于落盘条数 ③ 时间戳偏差是否为 0", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
