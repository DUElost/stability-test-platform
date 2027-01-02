# 修复 DevicePresenceWatcher 忽略 device_presence KV PUT 事件致重连设备 PG 状态滞留 OFFLINE（#4796）

Status: implemented
Class: bug-fix

## Decision

针对 `#4796`（预演实测 UNISOC 设备物理断连后重插，Go Agent 已持续直写 NATS KV `device_presence/dev.<serial>` 且 `adb_state=device`，但控制面 PG `device.status` 与 `pgsync` 滞留 `OFFLINE` 的缺陷），在严格满足上帝文件棘轮（`backend/services/telemetry_kv.py` ≤ 1,402 行）、单向无环分层（`.importlinter` C5）、零函数体内 `import` 与零同步 DB 约束下，新增 `backend/services/telemetry_kv_presence.py` 并在 `backend/services/telemetry_kv.py` 做薄接入：

1. **新增 `reconcile_device_presence_put`（`backend/services/telemetry_kv_presence.py`，489 行）**：
   - **反序列化与身份校验（零 DB）**：空载荷、损坏 Protobuf 字节、空 `host_id` 或 `delta.serial != key_serial` 均记录 debug 并返回 `False`，毒丸事件不击穿 watcher 循环；核对 `agent-go/internal/telemetry/publisher.go` 与 `proto/agent_v2.proto` 后确认 `DeviceTelemetryDelta` 无 `adb_connected` 字段，以 `adb_connected = (adb_state == "device")` 作为权威在线判定。
   - **稳态零写放大快路径（ADR-0074 D3）**：命中进程内 `TelemetryEdgeCache` 且宿主非 `OFFLINE`、设备连接态/宿主/非空元数据均匹配已确认态时直接返回 `False`（0 DB 会话、0 SQL、0 KV 写、0 WS 事件）。
   - **迟到 `PUT` 竞态双复验**：在进入 PG 事务前及持有 `FOR UPDATE` 行锁提交前，均通过 `kv_get_entry`（退回 `kv_get`）复验当前 KV 条目仍存活、非 `DEL/PURGE` 且未被更高 revision 的异态写入覆盖，防止迟到旧 `PUT` 复活已过期离线设备。
   - **严格锁序短异步事务（`Host → Device → DeviceLease`）**：仅使用 `AsyncSessionLocal`。未知 `host_id` 拒绝建幽灵主机并回滚；`host.status == "OFFLINE"` 且 `adb_connected` 时同事务复活主机 `ONLINE` 并刷新 `last_heartbeat`；保留 `#3856` 跨主机活跃租约护栏（仅非占位串号的 `MAINTENANCE` 欠账租约同事务迁移 `lease.host_id`，其余 `JOB`/`SCRIPT`/非欠账租约阻断改绑且不污染确认缓存）；复用 `_derive_device_business_status`（有活跃租约维持 `BUSY`、`unauthorized` 判 `ERROR`、`offline` 判 `OFFLINE`）并保护已有 `MAINTENANCE` 状态不被覆写；若 PG 行与 KV 结构态已一致（如重启冷缓存预热），执行 0 次 `UPDATE` 并回滚，仅回温内存缓存而不刷 `pgsync` 或发多余 WS 事件。
   - **落库后同步**：仅当 `pg_written == True` 时合并刷新 `pgsync.<host>`（跨机迁移同步清理旧宿主缓存与 `pgsync`），并通过注入的 `emit_ui_event` 回调发送 `ROOM_FLEET_DEVICES` 的 `v2.host.telemetry_edge` 事件。
2. **薄接入 `DevicePresenceWatcher._watch_loop`（`backend/services/telemetry_kv.py`，1,378 / 1,402 行）**：
   - 将 `DeviceStructuralState`、`HostStructuralState`、`_derive_device_business_status`、`encode_kv_segment`、`device_presence_key` 与 `_proto_to_platform_str` 下沉至 `telemetry_kv_presence.py` 并在 `telemetry_kv.py` 向后兼容重导出，保持 `telemetry_kv -> telemetry_kv_presence` 严格单向依赖；
   - `telemetry_kv.py` 提供 `reconcile_device_presence_put` 薄包装，绑定本模块 `_edge_cache`、`_emit_fleet_ui_event_best_effort`、`_load_pg_confirmed_state` 与 `_save_pg_confirmed_state`，完整保留既有 `monkeypatch.setattr(telemetry_kv_mod, "publish_ui_event", ...)` 可测性；
   - 启动初始快照阶段在 `live_entries_at_snapshot` 中缓存存活 `dev.*` 条目（若期间收到 `DEL/PURGE` 则移除），收到 `entry is None` 哨兵且 `reconcile_on_start=True` 时先执行既有 `reconcile_offline_devices_against_kv_snapshot`，再按 `sorted(live_entries_at_snapshot.items())` 全序对账滞留 `OFFLINE` 的存活设备，保证 `wait_ready()` 返回前即完成自愈；
   - `initial_sync_done=True` 后对实时到达的 `entry.operation not in ("DEL", "PURGE")`（兼容 `nats-py` `None` 与 `"PUT"`）调用 `reconcile_device_presence_put`。

## Alternatives

1. **由 Go Agent 在设备上线边沿同步回调 `POST /api/v2/telemetry/heartbeat`**：需跨端修改 `agent-go/` 并引入 HTTP 强依赖，且无法覆盖控制面重启期间漏接的启动快照自愈；本方案在控制面 watcher 单点闭合，零改 `agent-go/`、零改 OpenAPI/前端、零新迁移。
2. **直接把 `reconcile_device_presence_put` 塞入 `backend/services/telemetry_kv.py`**：该文件在基线上已处于 `1,402 / 1,402` 行（0 余量），会直接触发 `#736` 上帝文件棘轮失败；拆出单向无环子模块 `telemetry_kv_presence.py`（489 行）并将 `telemetry_kv.py` 压至 1,378 行，兼顾可读性与零架构退化。
3. **启动快照预热直接读取 `pgsync` 填充内存缓存**：若 `pgsync` 与 PG 事实发生漂移会导致滞留 `OFFLINE` 设备误命中快路径而跳过修复；改为冷缓存首次核验 PG（无偏离时 0 `UPDATE` 回滚并回温内存缓存），既保证真源一致又维持稳态 0 写放大。

## Verification

- 隔离 testcontainers PostgreSQL + 隔离 `nats:2.15.3-alpine -js` 容器运行：
  - `.venv/bin/python scripts/run_pytest.py backend/tests/test_telemetry_kv_v2.py backend/tests/test_monitoring_v2.py backend/tests/test_telemetry_v2_api.py tests/test_lock_order_collection_total_order.py -v`（全部通过，0 skip，覆盖断连 TTL 过期→Go 风格 `kv.put` 自动恢复 `ONLINE`/`pgsync`/`v2.host.telemetry_edge`、启动快照 `OFFLINE` 自愈与冷缓存零多余事件、连续 5 次高频稳态 `PUT` 触发 0 次 PG 会话、活跃 `JOB` 租约保 `BUSY` 与 `#3856` 跨机阻断、`MAINTENANCE` 欠账租约跨机迁移、手动 `MAINTENANCE` 态保护、`unauthorized → ERROR`、迟到 `PUT` 前置与锁内双复验拦截、未知主机/毒丸字节容错、离线主机复活与新设备建档，以及锁序全序契约）；
- 静态与治理门禁：
  - `.venv/bin/python tools/dev/check_god_files_ceiling.py --self-test && .venv/bin/python tools/dev/check_god_files_ceiling.py`（通过，`telemetry_kv.py` 1,378 / 1,402 行，`telemetry_kv_presence.py` 489 / 1,000 行）；
  - `.venv/bin/python tools/dev/check_inner_imports.py`（通过，602 / 602）；
  - `.venv/bin/python tools/dev/check_sync_db_ratchet.py`（通过，77 / 77）；
  - `PYTHONPATH=. .venv/bin/lint-imports --no-cache`（通过，C1–C5 全绿）；
  - `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`（通过）；
  - `.venv/bin/python scripts/run_gates.py check:quick`（19 项门禁全绿）。

## Revisit

- 当前 `reconcile_device_presence_put` 假定 `DeviceTelemetryDelta.adb_state == "device"` 为唯一在线连接态；若后续协议扩展（如新增显式 `adb_connected` 或扩展 ADB 在线状态枚举），需同步更新 `_parse_device_delta` 与 `_derive_device_business_status` 契约单测。
- 后续若继续治理 `telemetry_kv.py` 瘦身至 ≤ 1,000 行，可将其余离线过期与快照对账逻辑一并归拢至 `telemetry_kv_presence.py` 并在同 PR 核对 `tests/test_lock_order_collection_total_order.py` 中的 `_ADJUDICATED_SAFE` 登记。
