#!/usr/bin/env python3
"""TDengine 健康与 DDL 能力探针（只用标准库，不依赖 pydantic / taosrest）。

为什么单独写这个：2026-11-30 晚 TDengine 卡死，`SELECT 1` 能过但任何触到
`dcim` 库的语句都超时，而基于项目包写的 verify_writer_sql.py 因 Windows 侧
缺 pydantic 跑不起来。这个脚本只依赖 urllib，宿主机直接可跑。

判读顺序（从轻到重，**任何一步失败立即停**，不重试、不并发）：
    1. SELECT 1                  —— 适配层是否活着（不碰库）
    2. SELECT COUNT(*) m_1001    —— vnode 数据面是否活着
    3. DESCRIBE st_metric        —— 元数据面是否活着
    4. 建临时子表 → 5 条 ALTER → 读回 → 删表 —— DDL 能力
每一步打印耗时；超时阈值故意给到 120 s（TDengine 的 REST 超时不取消服务端
执行，短超时+重试只会把队列堆死）。

用法：
    python scripts/probe_tdengine_ddl.py           # 全量（含 DDL，会建/删临时表）
    python scripts/probe_tdengine_ddl.py --health  # 只做 1~3 步，不写库
"""

from __future__ import annotations

import argparse
import base64
import json
import time
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = REPO_ROOT / "deploy" / ".env"
TEMP_POINT = 999900


def read_env(key: str, default: str = "") -> str:
    if not ENV_FILE.is_file():
        return default
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(f"{key}=") and not line.startswith("#"):
            return line.split("=", 1)[1].strip()
    return default


def query(sql: str, auth: str, port: int, timeout: float) -> tuple[dict, float]:
    started = time.monotonic()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/rest/sql", data=sql.encode(),
        headers={"Authorization": auth},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response), time.monotonic() - started
    except Exception as exc:  # noqa: BLE001 - 探针要把任何异常都转成结论
        return {"code": -1, "desc": type(exc).__name__}, time.monotonic() - started


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TDengine 健康与 DDL 探针")
    parser.add_argument("--health", action="store_true", help="只做健康检查，不建表不写库")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="单条语句超时秒数，默认 120（短超时+重试会把服务端队列堆死）")
    args = parser.parse_args(argv)

    from _logfile import start_log

    start_log("probe-tdengine")

    port = int(read_env("PORT_TDENGINE_REST", "6041") or 6041)
    user = read_env("TDENGINE_USER", "root") or "root"
    password = read_env("TDENGINE_PASSWORD")
    if not password:
        print("[FAIL] deploy/.env 缺 TDENGINE_PASSWORD")
        return 2
    auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    print("== 1 适配层（不碰库）==")
    result, elapsed = query("SELECT 1", auth, port, args.timeout)
    print(f"  SELECT 1  {elapsed:6.1f}s  code={result.get('code')}")
    if result.get("code") != 0:
        print(f"[FAIL] 适配层不可用：{result.get('desc')}。先 docker restart cdcim-tsdb")
        return 1

    print("== 2 数据面（单张子表）==")
    result, elapsed = query("SELECT COUNT(*) FROM dcim.m_1001", auth, port, args.timeout)
    print(f"  m_1001    {elapsed:6.1f}s  code={result.get('code')}  {result.get('data')}")
    if result.get("code") != 0:
        print("[FAIL] vnode 数据面卡住 —— taosd 内部已挂，SELECT 1 能过是假象。")
        print("       处置：docker restart cdcim-tsdb，静置 60 s 后再探，不要连发语句。")
        return 1

    print("== 3 元数据面 ==")
    result, elapsed = query("DESCRIBE dcim.st_metric", auth, port, args.timeout)
    print(f"  DESCRIBE  {elapsed:6.1f}s  code={result.get('code')}  columns={len(result.get('data') or [])}")
    if result.get("code") != 0:
        print("[FAIL] 元数据面卡住，DDL 不可执行。")
        return 1

    if args.health:
        print("\n[OK] 健康检查通过（未做 DDL）。")
        return 0

    print("== 4 DDL 能力（临时表，结束必删）==")
    now = int(time.time() * 1000)
    steps = [
        ("建临时子表",
         f"INSERT INTO dcim.m_{TEMP_POINT} USING dcim.st_metric TAGS (1, 0, 0, 'unknown', 0) "
         f"VALUES ({now}, {TEMP_POINT}, 1.0, NULL, NULL, 0, 0, NULL, {now}, NULL, 0)"),
        ("ALTER room_id  ", f"ALTER TABLE dcim.m_{TEMP_POINT} SET TAG room_id = 7"),
        ("ALTER rack_id  ", f"ALTER TABLE dcim.m_{TEMP_POINT} SET TAG rack_id = 30012"),
        ("ALTER dev_type ", f"ALTER TABLE dcim.m_{TEMP_POINT} SET TAG device_type = 'ups'"),
        ("ALTER critical ", f"ALTER TABLE dcim.m_{TEMP_POINT} SET TAG critical_flag = 1"),
        ("读回 TAG      ",
         f"SELECT DISTINCT room_id, rack_id, device_type, critical_flag FROM dcim.m_{TEMP_POINT}"),
    ]
    ok = False
    try:
        for name, sql in steps:
            result, elapsed = query(sql, auth, port, args.timeout)
            print(f"  {name} {elapsed:6.1f}s  code={result.get('code')}  "
                  f"{str(result.get('data') or result.get('desc', ''))[:70]}")
            if result.get("code") != 0:
                print(f"[FAIL] 卡在「{name.strip()}」，后面的步骤不再执行（避免继续堆队列）。")
                return 1
        ok = True
    finally:
        result, elapsed = query(f"DROP TABLE IF EXISTS dcim.m_{TEMP_POINT}", auth, port, args.timeout)
        print(f"  删临时表  {elapsed:6.1f}s  code={result.get('code')}")

    print("\n[OK] ALTER ... SET TAG 语法与执行均正常，可以开始写回填脚本。" if ok
          else "\n[FAIL] DDL 验证未通过。")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    raise SystemExit(main())
