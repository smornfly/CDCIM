#!/usr/bin/env python3
"""验证 collector 磁盘缓冲 → telemetry.replay → stream → TDengine 这条补传路径。

P4 时这条路径**没有消费者**：collector 断连后把样本落 SQLite，恢复后补发到
`telemetry.replay`，而 stream 只订阅 `telemetry.raw`，于是补传数据滞留在 topic 里，
所有健康检查却都是绿的。本脚本用一个「短时断开总线」的受控故障把它压出来。

流程（全程只动 broker，不动其它容器）：
    记录基线 → 停 broker → 模拟器照常发数（collector 只能落盘）→ 启 broker
    → 轮询 TDengine，看是否出现 ts_source=2 且落在断连区间内的行

判据（对应 P5 批一 B1-0）：
    1) 新增 ts_source=2 的行数 > 0；
    2) 这些行的 ts 落在断连区间内（说明用的是原始采样时刻，不是补传时刻）；
    3) 宽限期内到达（默认 120 s），否则说明 replay 消费没跟上。

注意：脚本会停一次 cdcim-broker，务必在非验证窗口执行。
"""

from __future__ import annotations

from _logfile import start_log

import argparse
import base64
import shutil
import json
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SIMULATOR = REPO_ROOT / "tools" / "simulator" / "main.py"
ENV_FILE = REPO_ROOT / "deploy" / ".env"


def read_env(key: str, default: str = "") -> str:
    if not ENV_FILE.is_file():
        return default
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(f"{key}=") and not line.startswith("#"):
            return line.split("=", 1)[1].strip()
    return default


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def td_query(sql: str, port: int, user: str, password: str) -> list[list]:
    auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/rest/sql", data=sql.encode(),
        headers={"Authorization": auth},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        body = json.load(response)
    if body.get("code") != 0:
        raise RuntimeError(f"TDengine {body.get('code')}: {body.get('desc')}")
    return body.get("data") or []


def wait_port(host: str, port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def main(argv: list[str] | None = None) -> int:
    start_log("verify-replay-path")
    parser = argparse.ArgumentParser(description="补传路径验证（collector 缓冲 → telemetry.replay）")
    parser.add_argument("--outage-seconds", type=float, default=120.0,
                        help="总线断开时长，默认 120 s。必须大于 producer 的 request_timeout_ms(40 s)，"
                             "否则客户端内部缓冲会吸收断连，SQLite 落盘路径根本不触发")
    parser.add_argument("--points", type=int, default=20, help="模拟器测点数，默认 20")
    parser.add_argument("--devices", type=int, default=2, help="模拟器设备数，默认 2")
    parser.add_argument("--wait", type=float, default=120.0, help="恢复后等待补传落库的秒数，默认 120")
    parser.add_argument("--broker", default="cdcim-broker")
    parser.add_argument("--python", default=sys.executable, help="跑模拟器的解释器（需 paho-mqtt）")
    args = parser.parse_args(argv)

    port = int(read_env("PORT_TDENGINE_REST", "6041") or 6041)
    user = read_env("TDENGINE_USER", "root") or "root"
    password = read_env("TDENGINE_PASSWORD")
    if not password:
        print("[FAIL] deploy/.env 里没有 TDENGINE_PASSWORD，无法查询库。", file=sys.stderr)
        return 2

    print("== 0 预检 ==")
    if shutil.which("docker") is None:
        print("[FAIL] 找不到 docker CLI。本脚本要在 WSL / Ubuntu 侧执行（宿主 Windows 无 docker）。",
              file=sys.stderr)
        return 2
    for name in ("cdcim-broker", "cdcim-collector", "cdcim-stream", "cdcim-mqtt", "cdcim-tsdb"):
        running = docker("ps", "-q", "-f", f"name={name}", check=False).stdout.strip()
        print(f"  {name}: {'运行中' if running else '未运行'}")
        if not running:
            print(f"[FAIL] 容器 {name} 未运行，先起栈再验。", file=sys.stderr)
            return 2

    print("\n== 0.5 确认补传消费者已上线 ==")
    logs = docker("logs", "--tail", "800", "cdcim-stream", check=False)
    text = (logs.stdout or "") + (logs.stderr or "")
    if "replay_consumer_started" in text:
        print("  stream 已启动 cg-compute-replay 消费者")
    elif "replay_consumer_unavailable" in text:
        print("[FAIL] 补传消费者创建失败（topic 或 broker 未就绪），本脚本会白跑。",
              file=sys.stderr)
        print("       先看 docker logs cdcim-stream | grep replay_consumer_unavailable", file=sys.stderr)
        return 2
    else:
        print("[FAIL] 运行中的 stream 没有补传消费者——多半是**镜像没重建**，", file=sys.stderr)
        print("       旧代码里根本没有这段逻辑，跑下去只会得到「补传没落库」的假结论。", file=sys.stderr)
        print("       先执行：bash deploy/verify.sh quick（会重建 collector/stream 镜像）", file=sys.stderr)
        return 2

    print("\n== 1 记录基线 ==")
    before = td_query("SELECT COUNT(*) FROM dcim.st_metric WHERE ts_source = 2",
                      port, user, password)[0][0]
    started = int(time.time() * 1000)
    print(f"  ts_source=2 现有 {before} 行；断连区间起点 {time.strftime('%H:%M:%S')}")

    outage_end = started
    try:
        print(f"\n== 2 停 broker（断连 {args.outage_seconds:.0f}s）==")
        docker("stop", args.broker)
        print("  broker 已停：collector 无法写 Kafka，样本应转入 SQLite 缓冲")

        print("\n== 3 断连期间发数 ==")
        mqtt_user = read_env("MQTT_USER")
        mqtt_password = read_env("MQTT_PASSWORD")
        if not mqtt_user or not mqtt_password:
            print("[FAIL] deploy/.env 缺少 MQTT_USER / MQTT_PASSWORD，模拟器将无法通过 mosquitto 认证"
                  "（allow_anonymous false：TCP 能连上但收不到 CONNACK）。", file=sys.stderr)
            return 2
        command = [
            args.python, str(SIMULATOR),
            "--devices", str(args.devices), "--points", str(args.points),
            "--duration", str(int(args.outage_seconds)), "--seed", "17",
            "--username", mqtt_user, "--password", mqtt_password,
        ]
        # 末尾 4 项是 --username/--password 及其取值，打印时打码
        print("  执行：" + " ".join(command[:-4]) + " --username *** --password ***")
        # 子进程的 stdout 是原始终端 FD，不会经过 _logfile 的 tee，
        # 所以这里显式捕获再回灌——否则日志里看不到模拟器的 [summary]，
        # 也就没法回答「发了多少条、入库多少条」这个最关键的总账问题。
        sim = subprocess.run(command, timeout=args.outage_seconds + 120,
                             capture_output=True, text=True)
        for line in (sim.stdout or "").splitlines():
            print(f"  [模拟器] {line}")
        if sim.stderr:
            for line in sim.stderr.splitlines():
                print(f"  [模拟器!] {line}", file=sys.stderr)
        if sim.returncode != 0:
            print(f"[FAIL] 模拟器退出码 {sim.returncode}，断连期间没有发出去数据，本脚本无法继续。",
                  file=sys.stderr)
            print("       常见原因：MQTT 凭据不对（CONNACK 超时）、缺 paho-mqtt（用仓库 .venv 的 python）。",
                  file=sys.stderr)
            return 2
        outage_end = int(time.time() * 1000)

        # 断连时间不够长时，producer 会把这些消息留在内存缓冲里、恢复后直接补发到
        # telemetry.raw，SQLite 落盘路径根本不触发。此时脚本会得到「零补传」，
        # 但那是**测试没压到**，不是链路坏了——先看证据再决定要不要重启。
        clog = docker("logs", "--tail", "400", "cdcim-collector", check=False)
        ctext = (clog.stdout or "") + (clog.stderr or "")
        if "kafka_send_failed" in ctext:
            print("  证据：collector 已出现 kafka_send_failed，样本应已转入 SQLite 缓冲")
        else:
            print("  [WARN] 采集器日志里没有 kafka_send_failed —— 断连可能被客户端内存缓冲吸收了",
                  file=sys.stderr)
            print(f"         本次断连 {args.outage_seconds:.0f}s；producer 的 request_timeout_ms 默认 40 s，"
                  "断连短于它就不会落盘。可加大 --outage-seconds 后重跑。", file=sys.stderr)

        print(f"\n== 4 启 broker 并等就绪 ==")
        docker("start", args.broker)
        if not wait_port("127.0.0.1", 9092, 60):
            print("[FAIL] broker 60 s 未监听 9092。", file=sys.stderr)
            return 1
        print("  broker 就绪")
    finally:
        # 无论中间怎么失败，都要把 broker 拉起来，否则后面的手工排查全废
        if docker("ps", "-q", "-f", f"name={args.broker}", check=False).stdout.strip() == "":
            docker("start", args.broker, check=False)
            wait_port("127.0.0.1", 9092, 60)

    print(f"\n== 5 等补传落库（上限 {args.wait:.0f}s）==")
    deadline = time.monotonic() + args.wait
    rows = 0
    while True:
        # ts 落在断连区间内，才能证明「按原始采样时刻补写」而非「按补传时刻重写」
        rows = td_query(
            "SELECT COUNT(*) FROM dcim.st_metric WHERE ts_source = 2 "
            f"AND CAST(ts AS BIGINT) >= {started} AND CAST(ts AS BIGINT) <= {outage_end}",
            port, user, password,
        )[0][0]
        print(f"  断连区间内的补传行：{rows}", flush=True)
        if rows > 0:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(5)

    print("\n== 6 判读 ==")
    after = td_query("SELECT COUNT(*) FROM dcim.st_metric WHERE ts_source = 2",
                     port, user, password)[0][0]
    print(f"  ts_source=2 总量：{before} → {after}（+{after - before}）")
    print(f"  落在断连区间内：{rows} 行")

    if rows > 0:
        print("\n[INFO] PASS：telemetry.replay 已被消费，补传数据按原始 ts 落库。")
        return 0
    print("\n[FAIL] 断连区间内没有任何 ts_source=2 的行。排查顺序：", file=sys.stderr)
    print("  ① collector 是否真的缓冲了：docker logs cdcim-collector | grep -E 'kafka_send_failed|buffer_rows'",
          file=sys.stderr)
    print("  ② replay 是否发出：docker logs cdcim-collector | grep replay_flushed", file=sys.stderr)
    print("  ③ 消费组是否在消费：docker logs cdcim-stream | grep replay_consumer_started",
          file=sys.stderr)
    print("  ④ 补传是否写失败转 DLQ：docker logs cdcim-stream | grep -E 'batch_to_dlq|tdengine_write_failed'",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
