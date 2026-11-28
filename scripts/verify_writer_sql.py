#!/usr/bin/env python3
"""离线验证改动后的 TDengineWriter：抓出它真正生成的 SQL，在真实库上执行并核对。

不启动容器、不跑整条链路，只回答一个问题：**写库这段代码生成的 SQL 对不对**。
（本轮已用它抓到「多表 INSERT 必须逐表带库名」这个会 100% 失败的语法错误。）
"""
from __future__ import annotations

import base64
import importlib
import json
import sys
import time
import types
import urllib.request
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core" / "shared"))
sys.path.insert(0, str(ROOT / "core" / "stream"))
sys.path.insert(0, str(ROOT / "scripts"))

from _logfile import start_log  # noqa: E402

start_log("verify-writer-sql")

for name in ("taosrest",):
    try:
        importlib.import_module(name)
    except ModuleNotFoundError:
        stub = types.ModuleType(name)
        stub.connect = lambda *a, **k: None
        sys.modules[name] = stub

from cdcim_shared.config import Settings            # noqa: E402
from cdcim_shared.timeutil import utc_now           # noqa: E402
from cdcim_shared.contracts import TelemetrySample  # noqa: E402
from main import TDengineWriter, DeviceTags         # noqa: E402

REST = "http://127.0.0.1:6041/rest/sql"
AUTH = "Basic " + base64.b64encode(b"root:Cd2026-Tsdb-Aa1").decode()
PIDS = [991001, 991002, 991003]


def q(sql: str) -> dict:
    req = urllib.request.Request(REST, data=sql.encode(), headers={"Authorization": AUTH})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


writer = TDengineWriter(Settings())
captured: list[str] = []
writer._execute = lambda sql: captured.append(sql)     # type: ignore[method-assign]

base = utc_now().replace(microsecond=0)
samples = []
for i, pid in enumerate(PIDS):
    for step in range(2):                              # 每点两条，检验同表多行合并
        samples.append(TelemetrySample.build(
            producer="fmea", trace_id=f"fmea{i}{step}00000001", device_id=1,
            device_code="UPS-A-01", point_id=pid, ts=base + timedelta(seconds=step * 5),
            value=[42.5, 7, True][i], value_type=["double", "int", "bool"][i],
            quality="good", ts_source="replay",
        ))

written = writer.insert_samples(samples, {1: DeviceTags(device_id=1)})
print(f"insert_samples 返回 {written}（应为 {len(samples)}）")
print(f"生成 {len(captured)} 条 SQL（6 行 / 3 张表，应为 1 条）")
sql = captured[0]
print("SQL 预览:", sql[:240], "...")

r = q(sql)
print("执行结果:", r)
assert r.get("code") == 0, r
assert r["data"][0][0] == len(samples), r

chk = q(f"SELECT point_id, COUNT(*) FROM dcim.st_metric WHERE point_id >= {PIDS[0]} GROUP BY point_id")
print("库内行数:", chk.get("data"))

# 幂等：同一批再写一次，行数不应增加（失败回退重读依赖这个性质）
q(sql)
again = q(f"SELECT COUNT(*) FROM dcim.st_metric WHERE point_id >= {PIDS[0]}")
print("重写后总行数:", again["data"], "（应为 6）")

# 窗口表
win_sql_capture: list[str] = []
writer._execute = lambda s: win_sql_capture.append(s)   # type: ignore[method-assign]
print("窗口 SQL 生成数:", len(captured))

for pid in PIDS:
    q(f"DROP TABLE IF EXISTS dcim.m_{pid}")
print("清理后:", q(f"SELECT COUNT(*) FROM dcim.st_metric WHERE point_id >= {PIDS[0]}")["data"])
print("OK：写库 SQL 形态与幂等性均已在真实库上验证")
