-- ============================================================
-- T1.4 台账种子数据（2 机房 / 4 列 / 20 机柜 / 300 设备 / 2000 测点）
--
-- 与模拟器编号对齐：
--   测点 point_id 1001–3000  ←→  TDengine 子表 dcim.m_1001 … m_3000
--   设备 device_id 1–300     ←→  模拟器 device_id 1–300
-- 目的：让 T1.5 的 TAG 回填跑在真实规模上（2000 张子表 × 4~5 个 TAG），
--       而不是 20 个测点的玩具数据。
--
-- 幂等：全部 ON CONFLICT DO NOTHING，可重复执行；
--       显式 node_id / device_id / point_id 并 OVERRIDING SYSTEM VALUE，
--       末尾把三条 IDENTITY 序列推到 max(id)，避免后续自增撞主键。
--
-- 执行： bash deploy/seed-meta.sh
-- ============================================================

BEGIN;

-- ---------------- 1. 空间：机房(1-2) → 列(3-6) → 机柜(7-26) ----------------
INSERT INTO cdcim.space_node
    (node_id, node_code, node_name, node_type, parent_node_id, room_id, node_level)
OVERRIDING SYSTEM VALUE
SELECT r AS node_id,
       format('ROOM-%s', r),
       format('%s 机房', chr(64 + r)),
       'room', NULL, r, 1
  FROM generate_series(1, 2) AS r
ON CONFLICT DO NOTHING;

INSERT INTO cdcim.space_node
    (node_id, node_code, node_name, node_type, parent_node_id, room_id, node_level)
OVERRIDING SYSTEM VALUE
SELECT 2 + (r - 1) * 2 + c AS node_id,
       format('ROW-%s%s', r, chr(64 + c)),
       format('%s 机房 %s 列', chr(64 + r), chr(64 + c)),
       'row', r, r, 2
  FROM generate_series(1, 2) AS r, generate_series(1, 2) AS c
ON CONFLICT DO NOTHING;

INSERT INTO cdcim.space_node
    (node_id, node_code, node_name, node_type, parent_node_id, room_id, node_level, capacity_u)
OVERRIDING SYSTEM VALUE
SELECT 6 + (r - 1) * 10 + (c - 1) * 5 + k AS node_id,
       format('RACK-%s%s-%s', r, chr(64 + c), k),
       format('%s 机房 %s 列 %s 号柜', chr(64 + r), chr(64 + c), k),
       'rack',
       2 + (r - 1) * 2 + c,
       r, 3, 42
  FROM generate_series(1, 2) AS r,
       generate_series(1, 2) AS c,
       generate_series(1, 5) AS k
ON CONFLICT DO NOTHING;

-- ---------------- 2. 设备：300 台，均匀落在 20 个机柜 --------------------
-- 类型循环 ups / pdu / precision_ac / th_sensor / battery，
-- 与 device_type CHECK 约束一致；机柜按 (d-1)%20 轮转。
INSERT INTO cdcim.device
    (device_id, device_code, device_name, device_type, space_node_id,
     protocol_type, host, port, unit_id, critical_level, lifecycle_status, online_status)
OVERRIDING SYSTEM VALUE
SELECT d AS device_id,
       format('DEV-%s', lpad(d::text, 3, '0')),
       format('设备-%s', lpad(d::text, 3, '0')),
       (ARRAY['ups','pdu','precision_ac','th_sensor','battery'])[1 + ((d - 1) % 5)],
       7 + ((d - 1) % 20),
       'modbus_tcp',
       format('10.20.%s.%s', 1 + ((d - 1) / 20), 10 + ((d - 1) % 20)),
       502,
       1 + ((d - 1) % 16),
       CASE WHEN (ARRAY['ups','pdu','precision_ac','th_sensor','battery'])[1 + ((d - 1) % 5)]
                 IN ('ups','battery') THEN 1 ELSE 3 END,
       'in_service', 'online'
  FROM generate_series(1, 300) AS d
ON CONFLICT DO NOTHING;

-- ---------------- 3. 测点：2000 个，point_id 1001–3000 --------------------
-- device_id = 1 + ((point_id - 1001) % 300)，每台设备 6~7 个测点。
-- critical_flag 对 ups/battery/精密空调 的设备置真，回填时能看出 TAG 差异。
INSERT INTO cdcim.point_def
    (point_id, point_code, device_id, point_name, point_type, data_type,
     unit, register_addr, sample_interval_s, critical_flag, point_status)
OVERRIDING SYSTEM VALUE
SELECT p AS point_id,
       format('P-%s', p),
       1 + ((p - 1001) % 300),
       format('测点-%s', p),
       'analog', 'float32',
       CASE WHEN (1 + ((p - 1001) % 300)) % 5 = 1 THEN 'V'
            WHEN (1 + ((p - 1001) % 300)) % 5 = 2 THEN 'A'
            ELSE '℃' END,
       '4' || lpad(((1 + ((p - 1001) % 900))::text), 4, '0'),
       -- 约束 ck_point_def_interval 只允许 5/30（设计文档写「慢变 60 s」，按库内约束走）
       CASE WHEN (1 + ((p - 1001) % 300)) % 5 = 4 THEN 30 ELSE 5 END,
       (1 + ((p - 1001) % 300)) % 5 IN (1, 2, 3),
       'enabled'
  FROM generate_series(1001, 3000) AS p
ON CONFLICT DO NOTHING;

-- ---------------- 4. 序列推进 ----------------
SELECT setval(pg_get_serial_sequence('cdcim.space_node', 'node_id'),
              (SELECT max(node_id) FROM cdcim.space_node));
SELECT setval(pg_get_serial_sequence('cdcim.device', 'device_id'),
              (SELECT max(device_id) FROM cdcim.device));
SELECT setval(pg_get_serial_sequence('cdcim.point_def', 'point_id'),
              (SELECT max(point_id) FROM cdcim.point_def));

COMMIT;

-- ---------------- 5. 核对 ----------------
SELECT 'space_node' AS t, count(*) AS n FROM cdcim.space_node
UNION ALL SELECT 'device',    count(*) FROM cdcim.device
UNION ALL SELECT 'point_def', count(*) FROM cdcim.point_def
ORDER BY 1;
