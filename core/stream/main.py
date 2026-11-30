"""流计算：``telemetry.raw`` → TDengine 明细批写 + 60 s 降采样。

链路::

    cg-compute 消费 telemetry.raw
      ├─ 攒批 500 条 或 200 ms（先到者触发）
      ├─ INSERT INTO dcim.m_<point_id> USING dcim.st_metric TAGS (...)
      └─ 喂 60 s 滚动窗口 → 窗口关闭即写 dcim_1m.m_<point_id>

四条与设计文档挂钩的实现决定：

1. **子表懒建**（DB §4.2）：``CREATE TABLE IF NOT EXISTS`` 幂等，一测点一子表
   （``m_<point_id>``）。写入 ``ts`` 用**毫秒整数**而非时间字符串——库端对无偏移
   时间字符串的解释依赖 server 时区，一旦容器 TZ 改动，历史数据就会整体平移，
   而"时间戳不被加工"是 D-31 的底线。
2. **单分区 → worker = 1**（进程视图 §3.2）：``telemetry.raw`` 只有 1 个分区，
   同组并行度上限即 1；起第二个进程只会被 rebalance 踢出并引发 repeated rebalance。
3. **写失败重试 3 次（1/2/4 s + 抖动）后落 DLQ 并提交位点**（契约 §7.2）：
   单分区上"卡住"等于 4000 个测点全停，故把"不阻塞"排在"不丢"之前。
4. **聚合只调 :func:`window.aggregate`**：在线与重算共用同一函数（ADR-0007）。

P4 骨架的已知简化（详见《CDCIM-P4-DD-01》§5）：TAG 值 ``room_id`` / ``device_type``
用占位值，P5 由 ``meta.change`` 消费快照填充。
"""

from __future__ import annotations

import sys
from collections import deque
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))

import argparse
import asyncio
import json
import math
import random
import time
from collections.abc import Callable
from typing import Any

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from taosrest import connect as taos_connect

from cdcim_shared.config import Settings, get_settings
from cdcim_shared.contracts import TelemetrySample
from cdcim_shared.health import serve_with_health
from cdcim_shared.logging import configure_logging, get_logger, new_trace_id, trace_scope
from cdcim_shared.timeutil import to_iso_ms, to_millis, utc_now
from cdcim_shared.meta_snapshot import DeviceTags, MetaSnapshot, safe_device_type
from cdcim_shared.topics import ConsumerGroup, EventType, Topic
from meta_consumer import MetaConsumer, MetaLoader
from window import TumblingWindowAggregator, WindowResult

SERVICE = "stream-compute"

#: 契约 §7.2：3 次重试、1/2/4 s、+20% 抖动，总时长 ≤ 8 s
RETRY_DELAYS_S = (1.0, 2.0, 4.0)
RETRY_JITTER = 0.2

#: 单条 SQL 内最多拼多少张子表。TDengine 支持「一次 INSERT 写多表」，
#: 而 500 行若逐表各发一条 SQL 就是 500 次 HTTP 往返（每次 2~5 ms），
#: 吞吐会被锁在 200~300 行/秒，撑不住补传的 480 行/秒。
WRITE_SQL_MAX_TABLES = 100
#: 明细写失败连续多少轮后放弃该批（先落 DLQ 再提交位点）。
#: 原实现「一次失败即 DLQ + 提交」，TDengine 抖动一下就整批静默丢失；
#: 改为先回退位点重读同一批（同 ts 覆盖，幂等），连续失败才认输。
WRITE_FAILURES_BEFORE_DLQ = 5

#: E14 / E15 的存储编码（与 DB §4.1 ``quality TINYINT`` / ``ts_source TINYINT`` 一致）
QUALITY_CODES = {"good": 0, "uncertain": 1, "bad": 2, "stale": 3}
TS_SOURCE_CODES = {"device": 0, "gateway": 1, "replay": 2, "manual": 3}

log = get_logger(__name__)


class TDengineWriter:
    """TDengine REST 写入器（taospy 的 ``taosrest``，不依赖 native 客户端库）。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._conn: Any | None = None
        self._known_subtables: set[int] = set()

    def _connection(self) -> Any:
        if self._conn is None:
            self._conn = taos_connect(
                url=f"http://{self._settings.tdengine_host}:{self._settings.tdengine_rest_port}",
                user=self._settings.tdengine_user,
                password=self._settings.tdengine_password.get_secret_value(),
                timeout=self._settings.tdengine_timeout_s,
            )
        return self._conn

    def _execute(self, sql: str) -> None:
        if self._settings.tdengine_dry_run:
            log.info("tdengine_dry_run", msg="sql not executed", sql=sql[:400])
            return
        cursor = self._connection().cursor()
        try:
            cursor.execute(sql)
        finally:
            cursor.close()

    def ensure_subtable(self, tags: DeviceTags, point_id: int) -> None:
        """一测点一子表；已建过则跳过（进程内缓存，避免每条 INSERT 前都 CREATE）。"""
        if point_id in self._known_subtables:
            return
        db = self._settings.tdengine_database
        self._execute(
            f"CREATE TABLE IF NOT EXISTS {db}.m_{point_id} USING {db}.st_metric TAGS ({tags.as_sql()})"
        )
        self._known_subtables.add(point_id)

    def insert_samples(self, rows: list[TelemetrySample],
                       tags_by_point: dict[int, DeviceTags]) -> int:
        """按测点分组后合并成「一条 INSERT 写多表」，把 N 次 HTTP 往返压到 N/100。"""
        by_point: dict[int, list[TelemetrySample]] = {}
        for sample in rows:
            by_point.setdefault(sample.point_id, []).append(sample)

        db = self._settings.tdengine_database
        # 「一测点一子句」拼进同一条 INSERT（TDengine 多表写法）：
        #   INSERT INTO t1 USING st TAGS(..) VALUES (..),(..)  t2 USING st TAGS(..) VALUES (..)
        # 子表不存在时由该语句自动创建，热路径因此不再单独 CREATE（省一半往返）。
        parts: list[str] = []
        for point_id, samples in by_point.items():
            tags = tags_by_point.get(point_id) or DeviceTags(samples[0].device_id)
            values = ",".join(_sample_values(s) for s in samples)
            parts.append(
                f"{db}.m_{point_id} USING {db}.st_metric TAGS ({tags.as_sql()}) VALUES {values}"
            )
        for group in _chunks(parts, WRITE_SQL_MAX_TABLES):
            self._execute("INSERT INTO " + " ".join(group))
        return len(rows)

    def insert_windows(self, results: list[WindowResult]) -> int:
        """写 1 min 降采样表。``ts`` 取窗口起点（左闭），与查询侧 ``bucket`` 对齐。"""
        if not results:
            return 0
        db = self._settings.tdengine_downsample_db
        parts: list[str] = []
        for result in results:
            agg = result.agg
            # 1m 表 4 个 TAG：device_id / room_id / device_type / point_type。
            # 前三个来自快照，point_type 暂留 unknown（P6 随 point_def 的 point_type 一并接入）
            dtags = self._meta.tags_for(result.device_id)
            tags = (f"{result.device_id}, {dtags.room_id}, "
                    f"'{safe_device_type(dtags.device_type)}', 'unknown'")
            values = (
                f"({result.window_start_ms}, {result.point_id}, "
                f"{_num(agg.val_avg)}, {_num(agg.val_max)}, {_num(agg.val_min)}, "
                f"{_num(agg.val_first)}, {_num(agg.val_last)}, "
                f"{agg.sample_count}, {agg.valid_count}, {agg.quality_flag}, "
                f"{self._settings.agg_version})"
            )
            parts.append(
                f"{db}.m_{result.point_id} USING {db}.st_metric_1m TAGS ({tags}) VALUES {values}"
            )
        for group in _chunks(parts, WRITE_SQL_MAX_TABLES):
            self._execute("INSERT INTO " + " ".join(group))
        return len(results)


def _chunks(items: list[str], size: int) -> list[list[str]]:
    """把「表子句」切成若干组，控制单条 SQL 的长度。"""
    return [items[i:i + size] for i in range(0, len(items), size)]


def _num(value: float | None) -> str:
    """浮点字面量。``nan``/``inf`` 写成 NULL——TDengine 不接受这两个字面量。"""
    if value is None or not math.isfinite(value):
        return "NULL"
    return repr(float(value))


def _sample_values(sample: TelemetrySample) -> str:
    """一行的字面量。所有外部字段都经过类型转换或枚举映射，SQL 里不出现原始字符串。"""
    val_double = "NULL"
    val_int = "NULL"
    val_bool = "NULL"
    if isinstance(sample.value, bool):
        val_bool = "true" if sample.value else "false"
    elif isinstance(sample.value, int):
        val_int = str(sample.value)
    elif isinstance(sample.value, float):
        val_double = _num(sample.value)

    raw_val = _num(sample.raw_value)
    # source_batch 只允许 [A-Za-z0-9_-]，非法字符剔除（防注入，同时保持可读）
    batch = "".join(ch for ch in (sample.source_batch or "") if ch.isalnum() or ch in "-_")
    batch_literal = f"'{batch}'" if batch else "NULL"

    return (
        f"({to_millis(sample.ts)}, {sample.point_id}, {val_double}, {val_int}, {val_bool}, "
        f"{QUALITY_CODES[sample.quality]}, {TS_SOURCE_CODES[sample.ts_source]}, {raw_val}, "
        f"{to_millis(sample.produced_at)}, {batch_literal}, {1 if sample.is_late else 0})"
    )


class StreamWorker:
    """消费 → 攒批 → 写库 → 提交位点。单协程，无锁。"""

    def __init__(self, settings: Settings, writer: TDengineWriter) -> None:
        self._settings = settings
        self._writer = writer
        self._windows = TumblingWindowAggregator(settings.window_size_s)
        self._meta = MetaSnapshot()
        # T1.2/T1.3：快照由 meta.change 驱动。自订阅而非引入独立 meta 服务，
        # 理由见 meta_consumer.py 顶部（契约 §3.8 本就是各服务各消费）。
        # pg_dsn 是方法而非属性（返回值含密码，故意不做成属性以免被随手打印）
        self._meta_consumer = MetaConsumer(
            settings, self._meta, MetaLoader(settings.pg_dsn())
        )
        self._consumer: AIOKafkaConsumer | None = None
        self._producer: AIOKafkaProducer | None = None
        self._stop = asyncio.Event()
        # 一次 getmany 可能超量返回；超出的样本必须留到下一轮写，
        # 不能像原先那样 `batch[:max_rows]` 截断——那些位点下面会一起提交，等于静默丢数据。
        self._pending: deque[TelemetrySample] = deque()
        #: 明细写连续失败次数，达到阈值才放弃该批（见 _on_write_failure）
        self._write_failures = 0
        self._replay_write_failures = 0
        #: 补传主题（telemetry.replay）的独立消费者与它自己的溢出队列。
        #: 与在线消费完全分开：独立消费组、独立位点、独立攒批，
        #: 补传洪峰既不阻塞在线消费，也不会把在线位点提交到补传数据上。
        self._replay_consumer: AIOKafkaConsumer | None = None
        self._replay_pending: deque[TelemetrySample] = deque()
        self.counters: dict[str, int] = {
            "consumed": 0,
            "written": 0,
            "windows_closed": 0,
            "window_rows": 0,
            "late": 0,
            "dlq": 0,
            "retry": 0,
            "replay_consumed": 0,
            "replay_written": 0,
            "replay_error": 0,
            "meta_miss": 0,
        }

    # ------------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        self._consumer = AIOKafkaConsumer(
            Topic.TELEMETRY_RAW,
            bootstrap_servers=self._settings.kafka_bootstrap_servers,
            group_id=ConsumerGroup.COMPUTE,
            enable_auto_commit=False,          # 手动提交：先写库成功再提交（至少一次）
            auto_offset_reset="earliest",
            max_poll_records=self._settings.consumer_fetch_max_records,
        )
        await self._consumer.start()
        if self._settings.replay_consumer_enabled:
            await self._ensure_replay_consumer()
        self._producer = AIOKafkaProducer(
            bootstrap_servers=self._settings.kafka_bootstrap_servers,
            acks=self._settings.kafka_acks,
            linger_ms=self._settings.kafka_linger_ms,
            compression_type=self._settings.kafka_compression,
        )
        await self._producer.start()

    async def stop(self) -> None:
        self._stop.set()
        if self._consumer is not None:
            await self._consumer.stop()
        if self._replay_consumer is not None:
            await self._replay_consumer.stop()
        await self._meta_consumer.stop()
        if self._producer is not None:
            await self._producer.stop()

    # ------------------------------------------------------------------ 主循环

    async def run(self, *, once: bool = False, once_timeout_s: float = 10.0) -> int:
        await self.start()
        assert self._consumer is not None
        # 必须先装载快照再消费：否则首批样本会用占位 TAG 建子表
        await self._meta_consumer.load_initial()
        await self._meta_consumer.start()
        try:
            if once:
                return await self._run_once(once_timeout_s)
            ticker = asyncio.create_task(self._window_tick_loop(), name="window-tick")
            replay_task = (
                asyncio.create_task(self._replay_loop(), name="replay-consume")
                if self._settings.replay_consumer_enabled else None
            )
            meta_task = asyncio.create_task(self._meta_consumer.run(), name="meta-consume")
            try:
                while not self._stop.is_set():
                    await self._consume_cycle()
            finally:
                ticker.cancel()
                meta_task.cancel()
                if replay_task is not None:
                    replay_task.cancel()
                await asyncio.gather(
                    *[t for t in (ticker, replay_task, meta_task) if t is not None],
                    return_exceptions=True,
                )
            return 0
        finally:
            await self.stop()

    async def _run_once(self, timeout_s: float) -> int:
        assert self._consumer is not None
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            batch = await self._collect_batch()
            if batch:
                await self._flush(batch)
                log.info("once_done", msg="single batch processed", **self.counters)
                return 0
        log.warning("once_timeout", msg="no record consumed within timeout")
        return 0

    async def _consume_cycle(self) -> None:
        batch = await self._collect_batch()
        if batch:
            await self._flush(batch)

    async def _ensure_replay_consumer(self) -> bool:
        """确保补传消费者可用。返回是否可用。

        不能只在启动时试一次：容器常比 topic 先起来（verify.sh 里容器在
        step 3 起、13 个 topic 在 step 5 建），一次失败就会把整条补传路径
        永久降级成「静默不消费」——正是 P4 那个缺陷的翻版。
        """
        if self._replay_consumer is not None:
            return True
        try:
            consumer = AIOKafkaConsumer(
                Topic.TELEMETRY_REPLAY,
                bootstrap_servers=self._settings.kafka_bootstrap_servers,
                group_id=ConsumerGroup.COMPUTE_REPLAY,
                enable_auto_commit=False,
                auto_offset_reset="earliest",
                max_poll_records=self._settings.consumer_fetch_max_records,
            )
            await consumer.start()
        except Exception as exc:  # noqa: BLE001 - 补传旁路不可用不应阻断在线
            try:
                await consumer.stop()      # 半启动的对象要收掉，否则连接泄漏
            except Exception:              # noqa: BLE001
                pass
            log.warning("replay_consumer_unavailable",
                        msg="telemetry.replay consumer not ready, will retry",
                        error=type(exc).__name__)
            return False
        self._replay_consumer = consumer
        log.info("replay_consumer_started",
                 msg="consuming telemetry.replay with dedicated group",
                 group=ConsumerGroup.COMPUTE_REPLAY)
        return True

    async def _replay_loop(self) -> None:
        """消费 ``telemetry.replay``：collector 断连期间的磁盘缓冲补传数据。

        P4 时这条主题**没有任何消费者**——collector 把缓冲补发进来，stream 只订
        ``telemetry.raw``，数据就滞留在 topic 里，而所有健康检查都是绿的。
        它与「TDengine 口令假健康」同源：不是没实现，是实现完没人接。

        与在线路径的三点差异都是刻意的：

        1. **独立消费组** ``cg-compute-replay``：位点与在线互不影响，补传洪峰
           不会把在线位点推到补传数据上；
        2. **不进窗口聚合**（``aggregate=False``）：补传样本的 ``ts`` 必定早于
           当前水位线，窗口聚合会判 late 后丢弃，跑一遍只得到空结果；
           而且它们所属的窗口在断连前就关闭了，重开会让在线窗口乱序关闭。
           1 分钟粒度的补算留给「由 raw 重算」的离线任务；
        3. **异常不退出进程**：补传是旁路，一条暂时不可用的主题不能拖垮在线链路，
           出错只计数 + 记日志，1 s 后重试。
        """
        while not self._stop.is_set():
            try:
                if not await self._ensure_replay_consumer():
                    await asyncio.sleep(10.0)
                    continue
                assert self._replay_consumer is not None
                batch = await self._collect_from(self._replay_consumer, self._replay_pending)
                if not batch:
                    continue
                self.counters["replay_consumed"] += len(batch)
                await self._flush(batch, aggregate=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 旁路异常不得影响在线消费
                self.counters["replay_error"] += 1
                log.error("replay_loop_error", msg=str(exc)[:200],
                          error=type(exc).__name__, **self.counters)
                await asyncio.sleep(1.0)

    async def _collect_batch(self) -> list[TelemetrySample]:
        """在线路径攒批：500 条或 200 ms，先到者触发（契约 §6、数据架构 §3.5）。"""
        assert self._consumer is not None
        return await self._collect_from(self._consumer, self._pending)

    async def _collect_from(
        self, consumer: AIOKafkaConsumer, pending: deque[TelemetrySample]
    ) -> list[TelemetrySample]:
        """从指定消费者攒一批。在线与补传共用同一套攒批语义，只是队列各用各的。"""
        max_rows = self._settings.write_batch_max_rows
        batch: list[TelemetrySample] = []
        # 上一轮超量取出的样本优先写，保证顺序与「不丢」同时成立
        while pending and len(batch) < max_rows:
            batch.append(pending.popleft())

        deadline = time.monotonic() + self._settings.write_batch_max_delay_ms / 1000
        while len(batch) < max_rows:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            records = await consumer.getmany(
                timeout_ms=min(remaining_ms, self._settings.consumer_poll_timeout_ms),
                max_records=self._settings.consumer_fetch_max_records,
            )
            for messages in records.values():
                for message in messages:
                    sample = self._decode(message.value)
                    if sample is None:
                        continue
                    if len(batch) < max_rows:
                        batch.append(sample)
                    else:
                        pending.append(sample)   # 不截断，留到下一轮
            if batch and time.monotonic() >= deadline:
                break
        return batch

    def _decode(self, payload: bytes) -> TelemetrySample | None:
        """反序列化失败属不可重试错误（契约 §7.1）：计 DLQ 并跳过，绝不阻塞分区。"""
        try:
            sample = TelemetrySample.model_validate_json(payload)
        except ValueError as exc:
            self.counters["dlq"] += 1
            log.error("sample_invalid", msg=str(exc)[:200], payload_bytes=len(payload))
            return None
        self.counters["consumed"] += 1
        return sample

    # ------------------------------------------------------------------ 写库

    async def _flush(self, batch: list[TelemetrySample], *, aggregate: bool = True) -> None:
        """写一批并提交位点。

        ``aggregate=False`` 用于补传路径：这些样本的 ``ts`` 一定早于当前水位线，
        ``TumblingWindowAggregator`` 会把它们判为 late 后直接丢弃，进聚合只会白跑一趟；
        且它们所属的窗口在断连前就已关闭，重开会让在线窗口乱序关闭。
        1 分钟粒度的补算留给「由 raw 重算」的离线任务，不放宽水位线。
        """
        # TAG 按测点取：room_id/rack_id/device_type 是设备级，critical_flag 是测点级
        tags_by_point = {s.point_id: self._meta.tags_for(s.device_id, s.point_id) for s in batch}
        self.counters["meta_miss"] = self._meta.miss_count
        written = await self._with_retry(
            "insert_samples", lambda: self._writer.insert_samples(batch, tags_by_point)
        )
        if written is None:
            await self._on_write_failure(batch, aggregate=aggregate)
            return
        if aggregate:
            self._write_failures = 0
            self.counters["written"] += written
        else:
            self._replay_write_failures = 0
            self.counters["replay_written"] += written

        if aggregate:
            windows = self._windows.ingest_many(batch)
            closed = await self._with_retry(
                "insert_windows", lambda: self._writer.insert_windows(windows)
            )
            if closed is None:
                # 明细已落库；聚合失败不回滚明细（两条写路径独立，见数据架构 §3.5）
                await self._to_dlq_windows(windows)
            else:
                self.counters["windows_closed"] += len(windows)
                self.counters["window_rows"] += closed
        await self._commit(self._consumer if aggregate else self._replay_consumer)

    async def _on_write_failure(self, batch: list[TelemetrySample], *,
                                aggregate: bool = True) -> None:
        """写库失败：先回退位点重读同一批，连续失败才落 DLQ 并提交。

        原实现一次失败就 `DLQ + commit`，等于把整批样本标记成「已处理」——
        TDengine 抖动几秒，数据就静默消失，而这在 30 min 补传里几乎必然发生。
        回退重读的代价只是重复写入同 `ts`（TDengine 按主键覆盖，天然幂等）。
        """
        consumer = self._consumer if aggregate else self._replay_consumer
        pending = self._pending if aggregate else self._replay_pending
        failures = self._write_failures if aggregate else self._replay_write_failures
        assert consumer is not None
        failures += 1
        if aggregate:
            self._write_failures = failures
        else:
            self._replay_write_failures = failures

        if failures >= WRITE_FAILURES_BEFORE_DLQ:
            await self._to_dlq(batch, error_class="downstream_unavailable")
            await self._commit(consumer)
            log.error(
                "batch_to_dlq",
                msg="write failed repeatedly, batch parked in DLQ and offset committed",
                rows=len(batch),
                failures=failures,
                path="online" if aggregate else "replay",
            )
            if aggregate:
                self._write_failures = 0
            else:
                self._replay_write_failures = 0
            return

        # 待写队列里是本批之后才取出的样本，回退后会重新读到，先清掉避免重复
        pending.clear()
        try:
            await consumer.seek_to_committed()
        except Exception as exc:  # noqa: BLE001 - 回退失败则退回「落 DLQ + 提交」保底
            log.error("seek_back_failed", msg=str(exc)[:200],
                      path="online" if aggregate else "replay")
            await self._to_dlq(batch, error_class="downstream_unavailable")
            await self._commit(consumer)
            if aggregate:
                self._write_failures = 0
            else:
                self._replay_write_failures = 0
            return
        await asyncio.sleep(min(5.0, 0.5 * failures))

    async def _with_retry(self, operation: str, call: Callable[[], int]) -> int | None:
        """3 次退避重试，总时长 ≤ 8 s；仍失败返回 None（由调用方落 DLQ）。"""
        for attempt, delay in enumerate((0.0, *RETRY_DELAYS_S)):
            if delay:
                jittered = delay * (1 + random.uniform(-RETRY_JITTER, RETRY_JITTER))
                await asyncio.sleep(jittered)
            try:
                # 同步 DB 驱动一律离开事件循环（PY-06）
                return await asyncio.to_thread(call)
            except Exception as exc:  # noqa: BLE001 - 下游故障类型不可穷举
                self.counters["retry"] += 1
                log.warning(
                    "tdengine_write_failed",
                    msg="write attempt failed",
                    operation=operation,
                    attempt=attempt + 1,
                    error=type(exc).__name__,
                )
        return None

    async def _commit(self, consumer: AIOKafkaConsumer | None = None) -> None:
        target = consumer or self._consumer
        if target is None:
            return
        try:
            await target.commit()
        except Exception as exc:  # noqa: BLE001 - 位点提交失败会在下次 poll 重试
            log.error("offset_commit_failed", msg=str(exc)[:200])

    # ------------------------------------------------------------------ 旁路

    async def _to_dlq(self, batch: list[TelemetrySample], error_class: str) -> None:
        if self._producer is None or not batch:
            return
        payload = {
            "event_type": EventType.DEAD_LETTER,
            "schema_version": "1.0.0",
            "dlq_id": new_trace_id(),
            "origin_topic": Topic.TELEMETRY_RAW,
            "origin_partition": 0,
            "origin_offset": -1,
            "consumer_group": ConsumerGroup.COMPUTE,
            "error_class": error_class,
            "error_message": f"batch of {len(batch)} samples failed after retries",
            "attempt_count": len(RETRY_DELAYS_S) + 1,
            "first_failed_at": to_iso_ms(utc_now()),
            "payload_ref": None,
        }
        try:
            await self._producer.send_and_wait(
                Topic.DLQ_DEFAULT, value=json.dumps(payload, ensure_ascii=False).encode()
            )
            self.counters["dlq"] += len(batch)
        except Exception as exc:  # noqa: BLE001 - DLQ 也失败时只能记日志，位点仍要提交
            log.error("dlq_publish_failed", msg=str(exc)[:200], rows=len(batch))

    async def _to_dlq_windows(self, windows: list[WindowResult]) -> None:
        self.counters["dlq"] += len(windows)
        log.error("window_write_failed", msg="aggregates dropped to DLQ counter", rows=len(windows))

    # ------------------------------------------------------------------ 窗口兜底

    async def _window_tick_loop(self) -> None:
        """设备全部停报时，事件时间不再推进，最后一个窗口会永远开着。

        以墙钟兜底关闭（``now - 60 s`` 作为水位线）。这是**兜底**而非主路径：
        正常情况下水位线由事件时间推进，墙钟只处理"没有新数据"的边界。
        """
        while not self._stop.is_set():
            await asyncio.sleep(self._settings.window_size_s / 4)
            mark = to_millis(utc_now()) - self._settings.watermark_delay_s * 1000
            closed = self._windows.advance(mark)
            if not closed:
                continue
            rows = await self._with_retry("insert_windows_tick", lambda: self._writer.insert_windows(closed))
            if rows is None:
                await self._to_dlq_windows(closed)
            else:
                self.counters["windows_closed"] += len(closed)
                self.counters["window_rows"] += rows


def main() -> int:
    parser = argparse.ArgumentParser(description="CDCIM stream compute (telemetry -> TDengine)")
    parser.add_argument("--once", action="store_true", help="处理一批后退出")
    parser.add_argument("--timeout", type=float, default=10.0, help="--once 的等待上限（秒）")
    parser.add_argument(
        "--dry-run", action="store_true", help="只打印 SQL 不落库（本地无 TDengine 时冒烟）"
    )
    args = parser.parse_args()

    settings = get_settings()
    if args.dry_run:
        settings = settings.model_copy(update={"tdengine_dry_run": True})
    configure_logging(SERVICE, settings.log_level, json_output=settings.log_json)
    log.info("stream_starting", msg="bootstrap", **settings.safe_summary())

    with trace_scope(new_trace_id()):
        worker = StreamWorker(settings, TDengineWriter(settings))
        return asyncio.run(serve_with_health(worker.run(once=args.once, once_timeout_s=args.timeout), port=None if args.once else 8002))


if __name__ == "__main__":
    raise SystemExit(main())
