#!/usr/bin/env python3
"""P5-T1.5：按 PG 台账回填 TDengine 子表 TAG。

背景：P4 写入的 TAG 是占位值（``room_id=0`` / ``rack_id=0`` / ``device_type='unknown'``），
它们不参与查询过滤所以不污染结果，但"设备归属"这一列是缺的。本脚本把
``device`` / ``space_node`` / ``point_def`` 里的真值回填到 2000 张子表。

为什么一条条 ALTER：TDengine 3.3.2.0 **不支持批量修改 TAG 值**，
只能 ``ALTER TABLE <子表> SET TAG <名> = <值>``，一次一个标签。

设计约束（2026-11-30 那场 TDengine 故障换来的）：
- **先判断再执行**：先读一次 ``SHOW TABLE TAGS``，只改与台账不一致的标签；
  读不到才退化为全量设置（幂等，但语句数翻倍）。
- **失败即停**：任何一条返回非 0 就保存断点并退出，不重试堆积
  （REST 超时不会取消服务端执行，重试会把队列堆死）。
- **分批 + 断点**：默认每批 100 个测点，批间做一次 ``SELECT 1`` 心跳；
  断点写 ``deploy/logs/.backfill_tags.ckpt.json``，中断后重跑自动续。
- **默认 dry-run**：只打印计划与统计，``--apply`` 才真正下发。

用法：
    python scripts/backfill_tags.py                 # 预演：只统计要改多少条
    python scripts/backfill_tags.py --limit 20      # 预演前 20 个测点
    python scripts/backfill_tags.py --apply         # 真跑（分批、断点续跑）
    python scripts/backfill_tags.py --apply --reset-ckpt   # 忽略断点重来
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = REPO_ROOT / "deploy" / ".env"
CKPT = REPO_ROOT / "deploy" / "logs" / ".backfill_tags.ckpt.json"

# 与 core/stream/main.py 的 DeviceTags.as_sql 保持一致：TAG 里只允许这些字符
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789_"


def read_env(key: str, default: str = "") -> str:
    if not ENV_FILE.is_file():
        return default
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(f"{key}=") and not line.startswith("#"):
            return line.split("=", 1)[1].strip()
    return default


def safe_device_type(raw: str) -> str:
    """与写入侧同一套规则：白名单字符 + 截断 24，兜底 unknown。"""
    cleaned = "".join(ch for ch in (raw or "").lower() if ch in ALPHABET)[:24]
    return cleaned or "unknown"


@dataclass(frozen=True)
class Desired:
    point_id: int
    device_id: int
    room_id: int
    rack_id: int
    device_type: str
    critical_flag: int


class TdClient:
    """复用一条 HTTP 连接：10k 条 ALTER 若每次新建 TCP，光握手就要几分钟。"""

    def __init__(self, port: int, user: str, password: str, timeout: float = 30.0) -> None:
        self._host, self._port = "127.0.0.1", port
        self._auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self._timeout = timeout
        self._conn: http.client.HTTPConnection | None = None

    def _ensure(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        return self._conn

    def query(self, sql: str) -> dict:
        for attempt in (1, 2):
            conn = self._ensure()
            try:
                conn.request("POST", "/rest/sql", body=sql.encode(),
                             headers={"Authorization": self._auth,
                                      "Content-Type": "text/plain; charset=utf-8"})
                response = conn.getresponse()
                return json.loads(response.read().decode("utf-8"))
            except Exception:
                # 连接被对端关掉时重建一次；不在这里做业务级重试
                try:
                    conn.close()
                finally:
                    self._conn = None
                if attempt == 2:
                    raise
        raise RuntimeError("unreachable")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def fetch_desired(dsn: str, limit: int | None) -> list[Desired]:
    """一次查全台账：测点 → 设备 → 空间节点 → 祖先里的 rack。"""
    import asyncio

    import asyncpg

    sql = """
WITH RECURSIVE up AS (
    SELECT node_id, parent_node_id, node_type, room_id, node_id AS origin
      FROM cdcim.space_node
    UNION ALL
    SELECT s.node_id, s.parent_node_id, s.node_type, s.room_id, u.origin
      FROM cdcim.space_node s
      JOIN up u ON s.node_id = u.parent_node_id
),
rack_of AS (
    SELECT origin, min(node_id) AS rack_id FROM up WHERE node_type = 'rack' GROUP BY origin
)
SELECT p.point_id,
       d.device_id,
       sn.room_id,
       COALESCE(r.rack_id, 0) AS rack_id,
       d.device_type,
       CASE WHEN p.critical_flag THEN 1 ELSE 0 END AS critical_flag
  FROM cdcim.point_def p
  JOIN cdcim.device d      ON d.device_id = p.device_id
  JOIN cdcim.space_node sn ON sn.node_id = d.space_node_id
  LEFT JOIN rack_of r      ON r.origin = d.space_node_id
 WHERE p.point_status <> 'disabled'
 ORDER BY p.point_id
"""

    async def run() -> list[Desired]:
        conn = await asyncpg.connect(dsn)
        try:
            rows = await conn.fetch(sql)
        finally:
            await conn.close()
        out = [Desired(int(r["point_id"]), int(r["device_id"]), int(r["room_id"]),
                       int(r["rack_id"]), safe_device_type(r["device_type"]),
                       int(r["critical_flag"])) for r in rows]
        return out[:limit] if limit else out

    return asyncio.run(run())


def fetch_current(client: TdClient) -> dict[int, dict[str, object]] | None:
    """读现有 TAG。返回 {point_id: {...}}；读不到返回 None（退化为全量设置）。"""
    body = client.query("SHOW TABLE TAGS FROM dcim.st_metric")
    if body.get("code") != 0:
        print(f"  [WARN] 读取现有 TAG 失败（code={body.get('code')}），将按台账全量设置")
        return None
    rows = body.get("data") or []
    current: dict[int, dict[str, object]] = {}
    for row in rows:
        # [tbname, device_id, room_id, rack_id, device_type, critical_flag]
        if not row or len(row) < 6:
            continue
        tbname = str(row[0])
        if not tbname.startswith("m_"):
            continue
        try:
            pid = int(tbname[2:])
        except ValueError:
            continue
        current[pid] = {"device_id": int(row[1]), "room_id": int(row[2]),
                        "rack_id": int(row[3]), "device_type": str(row[4]),
                        "critical_flag": int(row[5])}
    return current


def build_statements(item: Desired, cur: dict[str, object] | None) -> list[str]:
    """只生成需要改的语句：值相同则不发。"""
    want = {"device_id": item.device_id, "room_id": item.room_id, "rack_id": item.rack_id,
            "device_type": item.device_type, "critical_flag": item.critical_flag}
    if cur is not None:
        want = {k: v for k, v in want.items() if cur.get(k) != v}
    table = f"dcim.m_{item.point_id}"
    out = []
    for key, value in want.items():
        literal = f"'{value}'" if key == "device_type" else str(int(value))
        out.append(f"ALTER TABLE {table} SET TAG {key} = {literal}")
    return out


def load_ckpt() -> int:
    if not CKPT.is_file():
        return 0
    try:
        return int(json.loads(CKPT.read_text(encoding="utf-8")).get("last_point_id", 0))
    except Exception:  # noqa: BLE001 - 断点损坏就从零开始，不该阻断
        return 0


def save_ckpt(point_id: int, stats: dict[str, int]) -> None:
    CKPT.parent.mkdir(parents=True, exist_ok=True)
    CKPT.write_text(json.dumps({"last_point_id": point_id, "stats": stats,
                                "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S")},
                               ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    from _logfile import start_log

    start_log("backfill-tags")

    parser = argparse.ArgumentParser(description="按 PG 台账回填 TDengine 子表 TAG")
    parser.add_argument("--apply", action="store_true", help="真正执行（默认只预演）")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个测点")
    parser.add_argument("--batch-size", type=int, default=100, help="每批测点数，默认 100")
    parser.add_argument("--reset-ckpt", action="store_true", help="忽略断点从头开始")
    args = parser.parse_args(argv)

    port = int(read_env("PORT_TDENGINE_REST", "6041") or 6041)
    user = read_env("TDENGINE_USER", "root") or "root"
    password = read_env("TDENGINE_PASSWORD")
    pg_db = read_env("PG_DB", "")
    pg_user = read_env("PG_USER", "cdcim") or "cdcim"
    pg_password = read_env("PG_PASSWORD")
    if not password or not pg_password:
        print("[FAIL] deploy/.env 缺 TDENGINE_PASSWORD 或 PG_PASSWORD")
        return 2
    pg_db = pg_db or "cdcim"
    dsn = f"postgresql://{pg_user}:{pg_password}@127.0.0.1:5432/{pg_db}"

    print(f"模式：{'执行（--apply）' if args.apply else '预演（不加 --apply 不会改任何数据）'}")
    print("== 1 读台账 ==")
    try:
        desired = fetch_desired(dsn, args.limit or None)
    except Exception as exc:  # noqa: BLE001 - 台账连不上时给出可操作的提示
        print(f"[FAIL] 读取 PG 台账失败：{type(exc).__name__}: {exc}")
        print("       确认 PG 在跑，且 device / space_node / point_def 已由 03-seed-meta.sql 灌入")
        return 2
    if not desired:
        print("[WARN] 台账为空（point_def 没有可用测点）。")
        print("       T1.5 的前提是 T1.4：先跑 deploy/initdb/03-seed-meta.sql 灌入台账。")
        return 0
    print(f"  台账测点：{len(desired)} 个")

    client = TdClient(port, user, password)
    try:
        print("== 2 读现有 TAG（读不到则全量设置）==")
        current = fetch_current(client)
        if current is not None:
            print(f"  现有子表：{len(current)} 张")

        start_from = 0 if args.reset_ckpt else load_ckpt()
        if start_from:
            desired = [d for d in desired if d.point_id > start_from]
            print(f"  断点续跑：跳过 point_id <= {start_from}，剩 {len(desired)} 个")

        print("== 3 生成并执行 ==")
        stats = {"points": 0, "statements": 0, "skipped": 0, "failed": 0}
        for index, item in enumerate(desired, 1):
            statements = build_statements(item, current.get(item.point_id) if current else None)
            if not statements:
                stats["skipped"] += 1
            else:
                stats["statements"] += len(statements)
                if args.apply:
                    for sql in statements:
                        body = client.query(sql)
                        if body.get("code") != 0:
                            stats["failed"] += 1
                            save_ckpt(item.point_id - 1, stats)
                            print(f"[FAIL] point {item.point_id}：code={body.get('code')} "
                                  f"{body.get('desc')}")
                            print(f"       已保存断点（last_point_id={item.point_id - 1}），修好后重跑即可续")
                            return 1
            stats["points"] += 1

            if index % args.batch_size == 0:
                if args.apply:
                    save_ckpt(item.point_id, stats)
                    if client.query("SELECT 1").get("code") != 0:
                        print("[FAIL] 批间心跳失败，已保存断点，停止执行")
                        return 1
                print(f"  [{index}/{len(desired)}] 语句 {stats['statements']} 条，"
                      f"跳过 {stats['skipped']} 个，失败 {stats['failed']}")

        if args.apply:
            save_ckpt(desired[-1].point_id, stats)
        print(f"\n[SUMMARY] points={stats['points']} statements={stats['statements']} "
              f"skipped={stats['skipped']} failed={stats['failed']} "
              f"mode={'apply' if args.apply else 'dry-run'}")
        if not args.apply:
            print("预演结束。确认数字合理后加 --apply 执行。")
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    raise SystemExit(main())
