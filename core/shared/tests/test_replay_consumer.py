"""补传路径（telemetry.replay）的隔离性：独立位点、不进窗口聚合。

P4 时这条主题没有消费者，collector 的磁盘缓冲补传写进去就滞留。
补上消费者之后，最容易出的两个错是：
1. 两个消费者共用 ``_pending`` 或共用 ``self._consumer`` → 补传洪峰把在线位点推走；
2. 补传样本仍进窗口聚合 → 这些 ts 必定早于水位线，被判 late 后白跑，
   还可能把在线窗口乱序关闭。

因此这里守住两件事：
- ``_flush(aggregate=False)`` 只写明细、只提交补传消费者，不碰在线计数器与聚合器；
- 攒批用的溢出队列按路径分开，互不消费。
"""
from __future__ import annotations

import importlib
import json
import sys
import types
from collections import deque
from typing import Any

import pytest

from cdcim_shared.config import Settings

# 容器里 taosrest / orjson 是硬依赖，本机开发环境可能没装；缺失时插空壳。
for _name in ("taosrest", "orjson"):
    try:
        importlib.import_module(_name)
    except ModuleNotFoundError:
        _stub = types.ModuleType(_name)
        _stub.connect = lambda *a, **k: None      # type: ignore[attr-defined]
        _stub.dumps = json.dumps                  # type: ignore[attr-defined]
        _stub.loads = json.loads                  # type: ignore[attr-defined]
        sys.modules[_name] = _stub

from cdcim_shared.contracts import TelemetrySample  # noqa: E402
from cdcim_shared.timeutil import utc_now          # noqa: E402
from main import StreamWorker                      # noqa: E402


class _FakeWriter:
    def __init__(self) -> None:
        self.sample_calls = 0
        self.window_calls = 0
        self.rows = 0

    def insert_samples(self, rows: list[Any], tags: dict[int, Any]) -> int:
        self.sample_calls += 1
        self.rows += len(rows)
        return len(rows)

    def insert_windows(self, windows: list[Any]) -> int:
        self.window_calls += 1
        return len(windows)


class _FakeConsumer:
    def __init__(self) -> None:
        self.commits = 0
        self.seeks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def seek_to_committed(self) -> None:
        self.seeks += 1

    async def getmany(self, timeout_ms: int, max_records: int) -> dict[Any, list[Any]]:
        return {}


def _sample(point_id: int = 1001) -> TelemetrySample:
    return TelemetrySample.build(
        producer="t0", trace_id="t0replay0000001", device_id=1, device_code="UPS-A-01",
        point_id=point_id, ts=utc_now(), value=1.5, value_type="double",
        quality="good", ts_source="replay",
    )


def _worker() -> tuple[StreamWorker, _FakeWriter, _FakeConsumer, _FakeConsumer]:
    writer = _FakeWriter()
    worker = StreamWorker(Settings(), writer)      # type: ignore[arg-type]
    online, replay = _FakeConsumer(), _FakeConsumer()
    worker._consumer = online                     # type: ignore[assignment]
    worker._replay_consumer = replay              # type: ignore[assignment]
    return worker, writer, online, replay


@pytest.mark.asyncio
async def test_replay_flush_skips_window_and_commits_own_offset() -> None:
    worker, writer, online, replay = _worker()
    batch = [_sample(), _sample(1002)]

    await worker._flush(batch, aggregate=False)

    assert writer.sample_calls == 1
    assert writer.window_calls == 0, "补传样本不得进入窗口聚合"
    assert replay.commits == 1 and online.commits == 0, "必须提交补传自己的位点"
    assert worker.counters["replay_written"] == 2
    assert worker.counters["written"] == 0, "不得计入在线计数"


@pytest.mark.asyncio
async def test_online_flush_still_aggregates_and_commits_online_offset() -> None:
    worker, writer, online, replay = _worker()
    await worker._flush([_sample()], aggregate=True)

    assert writer.sample_calls == 1
    assert writer.window_calls == 1, "在线路径必须照常写窗口"
    assert online.commits == 1 and replay.commits == 0
    assert worker.counters["written"] == 1
    assert worker.counters["replay_written"] == 0


@pytest.mark.asyncio
async def test_pending_queues_are_separate() -> None:
    worker, _, _, _ = _worker()
    worker._pending.append(_sample(1))            # type: ignore[operator]
    worker._replay_pending.append(_sample(2))     # type: ignore[operator]

    replay_batch = await worker._collect_from(worker._replay_consumer, worker._replay_pending)

    assert len(replay_batch) == 1
    assert not worker._replay_pending
    assert len(worker._pending) == 1, "补传取数不得动在线的溢出队列"
    assert isinstance(worker._pending, deque)
