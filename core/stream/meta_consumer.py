"""T1.2 元数据变更消费：订阅 ``meta.change``，驱动快照重载。

决策 D-1（独立 meta 服务 vs 各服务自订阅）：**选各服务自订阅**。

- 独立服务要再发一次主题、再落一次位点，多一跳、多一个容器，而它的产出
  「一份快照」对每个消费方都是私有的（stream 要 TAG、告警要规则、API 要权限）；
- 契约 §3.8 本来就写明 ``cg-meta`` 由「采集/流计算/告警/API 各一」，
  即每个服务各自消费——跟随契约即可，不必自造中心化组件；
- 代价是消费逻辑要在各服务里重复，而这个代价由 ``cdcim_shared.meta_snapshot``
  的统一实现抵消：各服务复用的正是同一份代码。

重载策略：**收到任何变更就整体重载**，不做增量。一次重载 2000 测点 < 100 ms，
而增量需要维护「哪条变更影响哪个索引」的反向映射——与规则引擎 §09 同一判断。
重载在后台进行，期间 ``MetaSnapshot`` 继续用旧版服务，不阻塞写入主链路。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from aiokafka import AIOKafkaConsumer
from cdcim_shared.config import Settings
from cdcim_shared.meta_snapshot import DeviceTags, MetaSnapshot
from cdcim_shared.topics import ConsumerGroup, Topic
from structlog import get_logger

log = get_logger(__name__)

#: 两次重载之间的最小间隔。台账连改 10 次不必重载 10 次，
#: 但要保证「30 s 内生效」（FR-M2-09）——2 s 去抖远小于该上限。
RELOAD_DEBOUNCE_S = 2.0
#: 重载失败后的退避
RELOAD_RETRY_S = 10.0


class MetaLoader:
    """从 PG 全量装载快照。只读，不写库。"""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    async def load(self) -> tuple[dict[int, DeviceTags], dict[int, int]]:
        import asyncpg

        device_sql = """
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
SELECT d.device_id,
       sn.room_id,
       COALESCE(r.rack_id, 0) AS rack_id,
       d.device_type
  FROM cdcim.device d
  JOIN cdcim.space_node sn ON sn.node_id = d.space_node_id
  LEFT JOIN rack_of r      ON r.origin = d.space_node_id
"""
        point_sql = """
SELECT point_id, device_id, critical_flag
  FROM cdcim.point_def
 WHERE point_status <> 'disabled'
"""
        conn = await asyncpg.connect(self._dsn)
        try:
            devices = await conn.fetch(device_sql)
            points = await conn.fetch(point_sql)
        finally:
            await conn.close()

        tags: dict[int, DeviceTags] = {}
        for row in devices:
            tags[int(row["device_id"])] = DeviceTags(
                device_id=int(row["device_id"]),
                room_id=int(row["room_id"] or 0),
                rack_id=int(row["rack_id"] or 0),
                device_type=str(row["device_type"] or "unknown"),
                critical_flag=0,       # 设备级占位，真正的值按测点覆盖
            )
        critical = {int(row["point_id"]): (1 if row["critical_flag"] else 0) for row in points}
        return tags, critical


class MetaConsumer:
    """``meta.change`` 消费者：版本去重 + 缺口标记 + 去抖重载。"""

    def __init__(self, settings: Settings, snapshot: MetaSnapshot,
                 loader: MetaLoader) -> None:
        self._settings = settings
        self._snapshot = snapshot
        self._loader = loader
        self._consumer: AIOKafkaConsumer | None = None
        self._stop = asyncio.Event()
        self._reload_due = asyncio.Event()
        self.counters: dict[str, int] = {
            "meta_events": 0,
            "meta_ignored": 0,     # 版本不前进（重复/乱序）
            "meta_reloads": 0,
            "meta_reload_fail": 0,
        }

    # ------------------------------------------------------------------ 生命周期

    async def load_initial(self) -> bool:
        """启动时先全量装载。失败不致命——快照查不到时写作只带 device_id。"""
        try:
            tags, critical = await self._loader.load()
        except Exception as exc:  # noqa: BLE001 - 台账不可用不得阻断数据链路
            # 带上异常文本：只记类型会把「方法没加括号」这类低级错误藏起来
            log.warning("meta_initial_load_failed", error=type(exc).__name__,
                        detail=str(exc)[:200],
                        msg="snapshot empty; samples will be written with device_id only")
            return False
        self._snapshot.replace(device_tags=tags, point_critical=critical,
                               version=self._snapshot.version)
        log.info("meta_snapshot_loaded", devices=len(tags), points=len(critical),
                 version=self._snapshot.version)
        return True

    async def start(self) -> None:
        try:
            self._consumer = AIOKafkaConsumer(
                Topic.META_CHANGE,
                bootstrap_servers=self._settings.kafka_bootstrap_servers,
                group_id=ConsumerGroup.META_STREAM,
                enable_auto_commit=True,
                auto_offset_reset="latest",   # 启动已全量装载，不必回放 30 天历史
                max_poll_records=100,
            )
            await self._consumer.start()
        except Exception as exc:  # noqa: BLE001 - 旁路不可用，保留静态快照
            self._consumer = None
            log.warning("meta_consumer_unavailable", error=type(exc).__name__)

    async def stop(self) -> None:
        self._stop.set()
        self._reload_due.set()
        if self._consumer is not None:
            await self._consumer.stop()

    # ------------------------------------------------------------------ 主循环

    async def run(self) -> None:
        """消费 + 重载两条线并发：消费只置标记，重载独立执行，互不阻塞。"""
        tasks = [asyncio.create_task(self._reload_loop(), name="meta-reload")]
        if self._consumer is not None:
            tasks.append(asyncio.create_task(self._consume_loop(), name="meta-consume"))
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _consume_loop(self) -> None:
        assert self._consumer is not None
        while not self._stop.is_set():
            try:
                records = await self._consumer.getmany(timeout_ms=500, max_records=100)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.error("meta_consume_error", error=type(exc).__name__)
                await asyncio.sleep(1.0)
                continue
            for messages in records.values():
                for message in messages:
                    self._handle(message.value)

    def _handle(self, raw: bytes) -> None:
        """只解析版本：快照内容靠重载，不靠事件里的字段（事件可能只带 changed_fields）。"""
        self.counters["meta_events"] += 1
        try:
            event: dict[str, Any] = json.loads(raw)
        except Exception:  # noqa: BLE001 - 坏消息不该拖垮消费
            self.counters["meta_ignored"] += 1
            log.warning("meta_event_undecodable")
            return

        payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
        version = payload.get("meta_version", event.get("meta_version"))
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = None

        advanced = self._snapshot.mark_stale(version)
        if version is not None and not advanced:
            # 版本不前进：重复投递或乱序到达的旧变更，按契约直接丢
            self.counters["meta_ignored"] += 1
            return
        self._reload_due.set()

    async def _reload_loop(self) -> None:
        last = 0.0
        while not self._stop.is_set():
            await self._reload_due.wait()
            self._reload_due.clear()
            wait = RELOAD_DEBOUNCE_S - (time.monotonic() - last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                tags, critical = await self._loader.load()
            except Exception as exc:  # noqa: BLE001 - 重载失败保留旧快照，稍后重试
                self.counters["meta_reload_fail"] += 1
                log.error("meta_reload_failed", error=type(exc).__name__,
                          msg="keep serving previous snapshot")
                await asyncio.sleep(RELOAD_RETRY_S)
                self._reload_due.set()
                continue
            self._snapshot.replace(device_tags=tags, point_critical=critical,
                                   version=self._snapshot.version)
            self.counters["meta_reloads"] += 1
            last = time.monotonic()
            log.info("meta_snapshot_reloaded", devices=len(tags), points=len(critical),
                     version=self._snapshot.version)
