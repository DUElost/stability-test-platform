# V2 竖切 1 单元 3（U3）：心跳 NATS KV 卸载、边沿触发异步落库与零同步 RPC 纯异步准入

Status: implemented
Class: feature

## Decision

落实 [`ADR-0074`](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md) D3 与 D4，消除现网两大高并发瓶颈（高频心跳写爆 PG 与 PRECHECK 同步 `verify_scripts` RPC 持锁停摆），全部能力默认经开关关闭（`STP_V2_TELEMETRY_KV_ENABLED=0`、`STP_V2_ADMISSION_ENABLED=0`），零影响现网 V1：

1. **ADR-0042 分域配置**：在 `backend/core/settings/v2_infra.py` 新增 `TelemetryAdmissionV2Settings`（5 项旋钮），同步 `backend/.env.example` 与 `docs/development/environment-variables.md`。
2. **心跳 NATS KV 卸载与边沿触发异步落库（`backend/services/telemetry_kv.py`）**：
   - 使用 `contracts/proto/agent_v2.proto` 标准 Protobuf 契约（`HostTelemetrySnapshot`、`DeviceTelemetryDelta`、`HostCapabilitiesSnapshot`）写入 NATS KV `device_presence`（TTL 45s）与 `host_capabilities`，对含冒号/点号的 Wi-Fi ADB 序列号实施无损单段键编码（`encode_kv_segment`/`decode_kv_segment`）；
   - 稳态巡检（电量、温度、磁盘、CPU、内存、稳态在线）仅写 NATS KV，零 PG 连接、零 SQL；仅结构性状态边变更（首见、在线翻转、实例重启、设备跨机迁移、机型/版本变化、设备消失或低频兜底同步周期到期）经 `AsyncSessionLocal` 执行短异步事务落库，并完整继承 `#3856` 活跃租约护栏、`#73` SoC 平台防覆盖与 `ADR-0038`/`ADR-0057` 退役只读语义；
   - 进程内边沿缓存冷启动/滚动重启时自动回查 NATS KV 恢复结构态，杜绝发版瞬间写库风暴；
   - 新增 `DevicePresenceWatcher` 监听 `device_presence` `dev.*` TTL 过期 `DEL`/`PURGE` 事件驱动异步离线标记（取代全表扫库 watchdog）。
3. **零同步 RPC 纯异步准入引擎（`backend/services/admission_v2.py`）**：
   - 彻底废止 PRECHECK 阶段的同步 `verify_scripts` RPC 与同步 SFTP 推脚本；
   - 并发读取 NATS KV `host_capabilities` 核验主机新鲜度、能力集与脚本/工具包摘要：退役主机确定性返回 `HOST_RETIRED`；失联/陈旧主机 0 阻塞即时回队 `HOST_NOT_READY`；缺包主机向 `STP_COMMANDS` 发布去重异步 `sync_packages` 指令后写回 `QUEUED`（保留 `enqueued_at`，遵守 ADR-0026 不变量 ④）；
   - 单次准入施加有界墙钟预算（默认 15s），超时确定性回队 `PRECHECK_STALE`；
   - Phase B 单短异步事务严格遵守 `PlanRun → PlanRunHost → Host → Device` 稳定升序行锁，原子物化 `JobInstance` 与递增 `lease_generation` 的 `DeviceLease`，并向 `STP_COMMANDS` 发布携带 `execution_epoch=1` 与 `lease_fencing_token` 的 Protobuf `StageDispatchCommand`。
4. **V2 路由与生命周期接线**：新增 `backend/api/schemas/telemetry_v2.py`、`backend/api/routes/telemetry_v2.py`（`/api/v2/telemetry/{heartbeat,capabilities,hosts/{host_id}/presence}` 与 `/api/v2/admission/evaluate/{plan_run_id}`）并在 `backend/main.py` 按开关装配。

## Alternatives

- **备选 1（仅在 V1 `heartbeat.py` 里把降采样间隔拉长到 300s 而不迁入 NATS KV）**：放弃。拉长降采样间隔会让前端与准入看到过期的实时电量/温度/在线态，且仍每次心跳打开同步 `SessionLocal` 更新 `host.last_heartbeat` 与 `device.last_seen`；迁入 NATS KV 既保持实时秒级可见，又把稳态 PG 写压降 ≥95%。
- **备选 2（NATS KV 存自定义 JSON 字典而非 `agent_v2.proto` Protobuf 二进制）**：放弃。竖切 2 Go Agent 将直接读写同一套 NATS KV 桶，复用已受 `proto-drift` 门禁守护的 `agent_v2_pb2` 可从源头保证 Python/Go 零契约漂移。

## Verification

- `tools/dev/env_inventory.py --write` 同步 `docs/development/environment-variables.md` 并通过 `env-inventory`；
- 单元 + 异步事务测试（`test_telemetry_kv_v2.py`、`test_admission_v2.py`、`test_telemetry_v2_api.py`），含 **150 Host × 25 Device 连续 20 拍稳态心跳验证 PG 写降幅 ≥95%**；
- 实连 `8.31` 原生 `nats-server v2.15.3`（`STP_TEST_NATS_URL`）跑通真实 KV 读写与 **50 并发含失联/缺包主机零 RPC 准入实测验证 p99 <150ms 且零挂死**；
- `scripts/run_gates.py check:quick`（全 17 项门禁）及 `check-internal-ip-leak`、`check_invariant_diff`、`collapse-blank-pollution`。

## Revisit

- 竖切 1 下一批（`V2-S1-U4`）将推进控制面双连接池非对称拆分与存量 69 个同步 DB 文件异步化收敛至 `DB_POOL_ENGINES=1`；
- 竖切 2 Go Agent 上线后，Agent 将直接通过 NATS 推送 `HostTelemetrySnapshot` 与 `HostCapabilitiesSnapshot` 并消费 `stp.commands.host.<id>.{sync_packages,dispatch}`。
