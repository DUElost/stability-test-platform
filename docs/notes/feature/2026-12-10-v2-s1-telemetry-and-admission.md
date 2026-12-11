# V2 竖切 1 单元 3（U3）：心跳 NATS KV 卸载、边沿触发异步落库与零同步 RPC 纯异步准入

Status: implemented
Class: feature

## Decision

落实 [`ADR-0074`](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md) D3 与 D4，消除现网两大高并发瓶颈（高频心跳写爆 PG 与 PRECHECK 同步 `verify_scripts` RPC 持锁停摆），全部能力默认经开关关闭（`STP_V2_TELEMETRY_KV_ENABLED=0`、`STP_V2_ADMISSION_ENABLED=0`），零影响现网 V1：

1. **ADR-0042 分域配置**：在 `backend/core/settings/v2_infra.py` 新增 `TelemetryAdmissionV2Settings`（5 项旋钮，其中兜底同步默认 `240s`，相对 `HOST_HEARTBEAT_TIMEOUT_SECONDS=300s` 保留 60s 安全余量），同步 `backend/.env.example` 与 `docs/development/environment-variables.md`。
2. **NATS KV 过期删除标记（ADR-43）与心跳卸载（`backend/core/nats_bus.py`、`backend/services/telemetry_kv.py`、`backend/tasks/session_watchdog.py`）**：
   - `build_default_topology` 与 `ensure_topology` 为 `device_presence` 显式启用 `limit_marker_ttl`（底层 `subject_delete_marker_ttl` + `allow_msg_ttl`），并对已存在 bucket 执行幂等原地升级，确保 TTL 到期真实发射 `Nats-Marker-Reason: MaxAge`（`PURGE`）事件；
   - 使用 `contracts/proto/agent_v2.proto` 标准 Protobuf 契约写入 NATS KV `device_presence` 与 `host_capabilities`，对含冒号/点号的 Wi-Fi ADB 序列号实施无损单段键编码；
   - 严格区分「瞬时观测 KV（`host.<id>`）」与「PG 已提交确认检查点（`host_capabilities/pgsync.<id>`）」：仅在 PG 短事务提交成功后更新缓存与检查点，被 `#3856` 活跃租约护栏阻断的设备不进入已确认缓存，确保首拍失败重试、租约释放后迁移与 `pg_periodic_sync` 周期对账均可收敛修复设备事实；
   - `DevicePresenceWatcher` 使用 `nats-py==2.17.0` 原生 `kv.watch("dev.*")` 签名，启动/重连时完成初始快照差集对账（仅限 V2 纳管主机），并在 `mark_device_offline_on_kv_expiry` 加锁内外二次核验 KV 最新 revision，防止迟到 `DEL`/`PURGE` 覆写新 `PUT`；
   - `session_watchdog` 过渡兼容 V2 KV 新鲜度：若主机在 V2 NATS KV 存在新鲜在线态，刷新 `last_heartbeat` 并跳过误判离线。
3. **零同步 RPC 纯异步准入与持久化派发 Outbox（`backend/services/admission_v2.py`）**：
   - 彻底废止 PRECHECK 阶段的同步 `verify_scripts` RPC 与同步 SFTP 推脚本；
   - 并发读取 NATS KV `host_capabilities` 核验主机新鲜度、能力集与包摘要：缺包主机异步发布 `sync_packages`（发布异常捕获并记入 blocker，绝不阻断回队 `QUEUED`）；
   - Phase B 单短异步事务按 `PlanRun → PlanRunHost → Host → Device` 稳定锁序原子物化 `JobInstance`、`DeviceLease` 并在同事务持久化 `run_context["v2_dispatch_outbox"]`（携带完整的 `StageStepSpec`、参数 JSON、专项 `specialty_key`、`effective_duration_seconds` 与包摘要）；
   - NATS 发布失败或提交后触发墙钟超时均如实返回 `dispatch_pending`，支持同 `attempt_id` 幂等重入或 `flush_pending_dispatches_v2` 后台补发，直至发布确认后清空 outbox 并转 `completed`；补发发前与写回均在 `PlanRun FOR NO KEY UPDATE` 下复验 `PlanRun=RUNNING`、run/host 级 `abort_requested`、`Job=PENDING` 与 `ACTIVE` 租约代次匹配，已中止或失租作业零发送并标记 `dispatch_state.status="cancelled"`。
4. **V2 路由与生命周期接线**：新增 `backend/api/schemas/telemetry_v2.py`、`backend/api/routes/telemetry_v2.py` 并在 `backend/main.py` 按开关装配。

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
