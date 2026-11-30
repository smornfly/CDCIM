"""T1.1 元数据快照：台账在内存中的版本化只读副本。

设计约束来自架构文档 §12 与数据字典 §4：

1. **版本单调递增**——``meta_version`` 只前进不回退，旧事件（版本更小）直接丢弃；
2. **过期不阻塞**——版本出现缺口时只置 ``stale``，消费方继续用旧快照服务，
   重载在后台进行，绝不阻塞写入主链路；
3. **全量重建而非增量**——一次重载 2000 测点不到 100 ms，而增量要维护
   「哪条变更影响哪个索引」的反向映射，复杂度远高于收益（与规则引擎
   §09「全量重建」同一判断）；
4. **纯内存无 I/O**——装载由调用方注入，便于单测，也避免把 asyncpg
   拖进这个被大量模块 import 的包。

TAG 的量纲要说清：``room_id`` / ``rack_id`` / ``device_type`` 是**设备级**，
``critical_flag`` 是**测点级**。所以 ``tags_for`` 同时接受 device_id 与 point_id。
"""
from __future__ import annotations

from dataclasses import dataclass

#: TAG 里允许出现的字符，与写入侧 ``as_sql`` 的 SQL 拼接规则严格一致
_TAG_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789_"


def safe_device_type(raw: str) -> str:
    """TAG 字面量里的设备类型：白名单字符 + 截断 24，空则 unknown。

    写入侧与回填脚本共用同一规则——两边不一致会让同一台设备在
    ``st_metric`` 与 ``st_metric_1m`` 里出现两种类型值。
    """
    cleaned = "".join(ch for ch in (raw or "").lower() if ch in _TAG_ALPHABET)[:24]
    return cleaned or "unknown"


@dataclass(frozen=True)
class DeviceTags:
    """``st_metric`` 的 5 个 TAG。"""

    device_id: int
    room_id: int = 0
    rack_id: int = 0
    device_type: str = "unknown"
    critical_flag: int = 0

    def as_sql(self) -> str:
        """TAG 字面量。``device_type`` 过白名单，SQL 内不拼接任何外部原文。"""
        return (
            f"{int(self.device_id)}, {int(self.room_id)}, {int(self.rack_id)}, "
            f"'{safe_device_type(self.device_type)}', {1 if self.critical_flag else 0}"
        )


class MetaSnapshot:
    """设备级 TAG + 测点级 critical_flag 的只读视图。"""

    def __init__(self) -> None:
        self._device_tags: dict[int, DeviceTags] = {}
        self._point_critical: dict[int, int] = {}
        self._version = 0
        self._stale = True          # 未装载前一律视为过期
        self._miss = 0

    # ------------------------------------------------------------------ 只读属性

    @property
    def version(self) -> int:
        return self._version

    @property
    def is_stale(self) -> bool:
        return self._stale

    @property
    def size(self) -> int:
        return len(self._device_tags)

    @property
    def miss_count(self) -> int:
        """查不到设备的次数。持续增长说明台账与数据不同步，应告警。"""
        return self._miss

    # ------------------------------------------------------------------ 写入

    def replace(self, *, device_tags: dict[int, DeviceTags],
                point_critical: dict[int, int], version: int) -> None:
        """整体替换（重载完成时调用）。单线程 asyncio 下赋值即原子。"""
        self._device_tags = device_tags
        self._point_critical = point_critical
        if version >= self._version:
            self._version = version
        self._stale = False

    def mark_stale(self, version: int | None = None) -> bool:
        """收到变更事件时标记过期。返回版本是否前进（用于判定重复/乱序）。"""
        advanced = version is not None and version > self._version
        if advanced:
            self._version = int(version)
        self._stale = True
        return advanced

    # ------------------------------------------------------------------ 读取

    def tags_for(self, device_id: int, point_id: int | None = None) -> DeviceTags:
        """按设备取 TAG；带上 point_id 时用测点级 critical_flag 覆盖。"""
        tags = self._device_tags.get(int(device_id))
        if tags is None:
            self._miss += 1
            # 查不到也要能写：只带 device_id，其余留占位，绝不阻塞主链路
            return DeviceTags(device_id=int(device_id))
        if point_id is None:
            return tags
        critical = self._point_critical.get(int(point_id))
        if critical is None or critical == tags.critical_flag:
            return tags
        return DeviceTags(device_id=tags.device_id, room_id=tags.room_id,
                          rack_id=tags.rack_id, device_type=tags.device_type,
                          critical_flag=critical)
