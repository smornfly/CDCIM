"""攒批边界：一次 getmany 超量返回时，多出的样本必须留到下一轮，不能截断丢弃。

背景（2026-11-28 实跑发现）：原实现先 `batch.append` 全部样本，再
`return batch[:max_rows]` 截断，而 `_flush` 之后 `commit()` 提交的是
**getmany 已推进的全部位点**——被截掉的样本既没写库、又已被标记消费，
属静默丢数据。正式口径（2 000 测点）下实测入库率 45%，这一处与采集器
吞吐不足叠加，共同造成「补传完成但库里只有一半」。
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

# 容器里 taosrest / orjson 是硬依赖，本机开发环境可能没装。
# 仅在缺失时插入空壳：被测的是攒批边界，不触碰这两个库。
for _name in ("taosrest", "orjson"):
    try:
        importlib.import_module(_name)
    except ModuleNotFoundError:
        _stub = types.ModuleType(_name)
        _stub.connect = lambda *a, **k: None          # type: ignore[attr-defined]
        _stub.dumps = json.dumps                      # type: ignore[attr-defined]
        _stub.loads = json.loads                      # type: ignore[attr-defined]
        sys.modules[_name] = _stub

from main import StreamWorker  # noqa: E402


class _Msg:
    def __init__(self, value: bytes) -> None:
        self.value = value


class _StubConsumer:
    """按轮次返回固定批量，模拟 broker 一次投递超出可写上限。"""

    def __init__(self, rounds: list[list[bytes]]) -> None:
        self._rounds = rounds
        self.calls = 0

    async def getmany(self, timeout_ms: int, max_records: int) -> dict[Any, list[_Msg]]:
        if self.calls >= len(self._rounds):
            return {}
        payloads = self._rounds[self.calls]
        self.calls += 1
        return {("telemetry.raw", 0): [_Msg(p) for p in payloads]}


def _processor(max_rows: int) -> StreamWorker:
    settings = Settings(write_batch_max_rows=max_rows, consumer_fetch_max_records=max_rows * 2)
    processor = StreamWorker(settings, writer=None)   # type: ignore[arg-type]
    # 解码与攒批无关，替换成透传，专注检验边界
    processor._decode = lambda payload: payload          # type: ignore[assignment]
    return processor


@pytest.mark.asyncio
async def test_oversized_fetch_is_deferred_not_dropped() -> None:
    max_rows, fetch = 50, 70              # 一次拉取比可写的多 20 条
    processor = _processor(max_rows)
    processor._consumer = _StubConsumer([[b"a"] * fetch])   # type: ignore[assignment]

    first = await processor._collect_batch()
    assert len(first) == max_rows, "首轮只应交出上限条数"
    assert len(processor._pending) == fetch - max_rows, "超出部分必须留在待写队列"

    second = await processor._collect_batch()
    assert second == [b"a"] * (fetch - max_rows), "第二轮必须把欠的全部写掉"
    assert not processor._pending


@pytest.mark.asyncio
async def test_pending_served_before_new_fetch() -> None:
    processor = _processor(10)
    processor._pending.extend([b"old"] * 4)
    processor._consumer = _StubConsumer([[b"new"] * 10])    # type: ignore[assignment]

    batch = await processor._collect_batch()
    assert batch[:4] == [b"old"] * 4, "上一轮的欠账要先还，保证顺序"
    assert batch[4:] == [b"new"] * 6
    assert processor._pending == deque([b"new"] * 4)
