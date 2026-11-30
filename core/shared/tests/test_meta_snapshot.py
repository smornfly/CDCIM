"""T1.1 快照逻辑：版本语义、设备级/测点级两级 TAG、缺失兜底。

这里的用例不碰 Kafka / PG，只验证纯内存逻辑——快照是 TAG 正确性的最后一道
闸门，写错了会让所有新子表带错标签，且错误会被 ``CREATE TABLE IF NOT EXISTS``
永久固化（已存在的子表不会因为后续 INSERT 的 TAGS 而改变）。
"""
from __future__ import annotations

from cdcim_shared.meta_snapshot import DeviceTags, MetaSnapshot, safe_device_type


def _snapshot() -> MetaSnapshot:
    snap = MetaSnapshot()
    snap.replace(
        device_tags={242: DeviceTags(242, room_id=1, rack_id=8, device_type="pdu")},
        point_critical={2442: 1, 2443: 0},
        version=7,
    )
    return snap


def test_device_level_tags() -> None:
    tags = _snapshot().tags_for(242)
    assert tags.as_sql() == "242, 1, 8, 'pdu', 0"


def test_point_level_critical_overrides_device() -> None:
    snap = _snapshot()
    assert snap.tags_for(242, 2442).as_sql() == "242, 1, 8, 'pdu', 1"
    assert snap.tags_for(242, 2443).as_sql() == "242, 1, 8, 'pdu', 0"


def test_unknown_point_falls_back_to_device_tags() -> None:
    # point_id 不在 point_def 里时，仍应用设备级 TAG，不能整条退化成占位值
    assert _snapshot().tags_for(242, 999999).as_sql() == "242, 1, 8, 'pdu', 0"


def test_unknown_device_falls_back_and_counts_miss() -> None:
    snap = _snapshot()
    before = snap.miss_count
    tags = snap.tags_for(999)
    assert tags.as_sql() == "999, 0, 0, 'unknown', 0"
    assert snap.miss_count == before + 1, "缺失必须可观测，否则台账不同步无人发现"


def test_version_only_moves_forward() -> None:
    snap = _snapshot()
    assert snap.mark_stale(7) is False, "同版本重复投递不算前进"
    assert snap.mark_stale(6) is False, "旧版本必须丢弃"
    assert snap.version == 7
    assert snap.mark_stale(9) is True
    assert snap.version == 9


def test_stale_until_replaced() -> None:
    snap = MetaSnapshot()
    assert snap.is_stale is True
    snap.replace(device_tags={}, point_critical={}, version=1)
    assert snap.is_stale is False
    snap.mark_stale(2)
    assert snap.is_stale is True


def test_device_type_is_sanitized() -> None:
    # 台账里出现非法字符时不能把 SQL 拼坏，只能退化为白名单内的字符
    assert safe_device_type("UPS") == "ups"
    assert safe_device_type("a'b;drop") == "abdrop"
    assert safe_device_type("") == "unknown"
    assert len(safe_device_type("x" * 40)) == 24
