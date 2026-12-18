# Agent Note: V2-S3-U2 控制面实时日志漏斗纯异步消费器、PG 原生去重与代表证据顺位切换

Status: implemented
Class: feature
Date: 2026-12-18
Related: [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)、[ADR-0077](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)、[ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)、`backend/services/log_funnel_v2.py`、`backend/models/log_funnel_v2.py`

## Decision

落地竖切 3 第二单元（`V2-S3-U2`），构建控制面侧纯异步 V2 实时日志漏斗消费闭环（与 `V2-S3-U1` Go Agent 端侧采集/直传协议 1:1 咬合，默认 `STP_V2_LOG_FUNNEL_ENABLED=False` 零影响现网 V1）：

1. **单数命名 V2 漏斗事实表与迁移（`backend/models/log_funnel_v2.py`、`f20261218a3u2`）**：
   - `v2_job_stream_state`：按 `job_id` 唯一记录代次围栏（`execution_epoch` / `lease_fencing_token`）、Stage 3 `LaunchReceipt`、Stage 4B `CollectorHealth`、实时消费水位（`max_received_seq` / `received_occurrence_count`）及 `JobCompletionReport`/`JobCompletionAck` 终态水印；
   - `v2_log_occurrence`：按 `occurrence_key` 唯一幂等存储双平台（MTK/UNISOC）发生摘要，关联既有长期事实表 `issue_signature` / `issue_occurrence`（经 `issue_fact_store.py` 新增纯异步 `ON CONFLICT` 入口写入，完整继承 ADR-0056 / ADR-0062 I1），并由 PostgreSQL 部分唯一索引 `uq_v2_log_occ_active_representative` 硬保证同一 `(root_plan_run_id, platform, build_version, issue_signature_id)` 切片至多存在 1 条 `GRANTED`/`VERIFIED` 代表；缺失或 `"unknown"` 版本显性标记 `build_version_missing=True` 且置空 `build_version=""`，杜绝 `#4417` 伪版本污染。
2. **纯异步五类权威事件处理与代表顺位切换（`backend/services/log_funnel_v2.py`）**：
   - 全模块严格使用 `AsyncSessionLocal`，零同步 `SessionLocal`（保持 `check_sync_db_ratchet.py` 零回流）；
   - `ingest_collector_health` 拒绝旧 `execution_epoch` / 乱序回退心跳，且在活跃告警态下要求同序号 `OK` 携带严格更新的 `last_poll_ok_at` 防止重投旧 `OK` 熄灭告警，非 `OK` 状态立即经 EventHub 发出 `v2.collector.health_alert` 显性告警（根治 `#3786`）；
   - `ingest_log_occurrence` 显式拒绝超长 `occurrence_key`（>64 字符按毒丸 `term()` 防静默截断），幂等落库后为无活跃代表的问题组原子抢占代表槽位，事务提交后离线签发 `ObjectRole.EVIDENCE`（`runs/<root_run>/evidence/...`）预签名 PUT URL 并向 `stp.commands.host.<enc_host>.upload_grant` 下发授权；NATS 发布瞬态失败自动回滚 `GRANTED → NONE` 防孤儿占位；
   - `ingest_upload_receipt` 强制校验 `(execution_epoch, lease_fencing_token)` 围栏（ADR-0074 D5.1），采用无锁两阶段核验（绝不持 PG 行锁跨网络调对象存储）：先经 `stat_object` 核验真实对象存在与大小一致，瞬态 `ObjectStoreError` 上抛供 JetStream 指数退避 `nak` 重试；确定性失败或缺失立即释放部分唯一索引槽位，按「优先异主机 → 异串号 → 最早发生」自动顺位切换下一候选；`reconcile_expired_representative_grants` 逐条隔离发布异常防止同批孤儿 `GRANTED`，并兜底补选无活跃代表的遗留 `NONE` 组；
   - `ingest_job_completion` 实现 `07-execution-protocol §1` 与 `ADR-0074 D5.1/D5.2` 全链路围栏：已终态优先判旧代次/租约返回 `TERMINAL_ACK_STALE_EPOCH_OR_LEASE`、再判同代次幂等/载荷冲突；严禁 `JobStatus.UNKNOWN` 绕过 `JobResumeRequest/Response` 直接落终态并强校验活跃租约未过期 `expires_at > now`；原子完成 ADR-0061 逐专项解除欠账清算（`handle_job_lease_release`）与 `on_job_terminal` 异步聚合唤醒；回发 `JobCompletionAck` 强制使用单次唯一 `Nats-Msg-Id`（`ack:<cid>:<ts_ms>:<rand>`），彻底规避 `STP_COMMANDS` 2 分钟去重窗吞掉重发 ACK 导致 Agent Outbox 永久重试；同代次乱序迟到的 `LogOccurrenceSummary` 在终态后仍可幂等吸收对齐水线（ADR-0076 D3.2）。
3. **Lifespan 安全接线与配置（`backend/core/settings/v2_infra.py`、`backend/main.py`）**：
   - 新增 `LogFunnelV2Settings`（5 项 `STP_V2_LOG_FUNNEL_*` 配置，默认关闭），并在 `main.py` lifespan 中确保在 `connect_nats_bus()`、`start_event_hub()` 与 `init_object_store()` 之后启动 `V2LogFunnelConsumer`（使用 `ConsumerConfig(filter_subjects=FUNNEL_FILTER_SUBJECTS, max_deliver=-1)` 过滤非漏斗噪声，毒丸 `term()`、瞬态错 2s→60s 指数退避 `nak`，停机有界排空后再取消），停机时先停消费器再关闭总线与对象存储。

## Alternatives

1. **在 `v2_log_occurrence` 中直接绕开 `issue_signature` / `issue_occurrence` 另建平级问题表**：不采用。违背 ADR-0056 / ADR-0062 I1 长期事实资产继承原则，会割裂历史问题跨轮追踪；通过在 `issue_fact_store.py` 增补纯异步 `ON CONFLICT` 入口，既保持单一写表权又消除并发竞态。
2. **仅靠应用层内存锁保证单代表选择**：不采用。多控制面实例下进程内锁无效；改用 PostgreSQL 部分唯一索引 `uq_v2_log_occ_active_representative` + `SAVEPOINT` 冲突捕获，在数据库层硬保证并发零双选。
3. **在持 PG `FOR UPDATE` 行锁期间直接调用 SeaweedFS `stat_object`**：不采用。对象存储慢响应会放大 PG 行锁持有与连接池占用；拆为无锁快查 → 网络 `stat_object` → 短事务 CAS 更新两阶段。

## Verification

- 使用 cgroup 内存保护 runner（`.venv/bin/python scripts/run_pytest.py`）在独立 testcontainers PostgreSQL 运行 `backend/tests/test_log_funnel_v2.py`（覆盖双端对象键、LaunchReceipt 围栏、CollectorHealth 显性告警与旧代次拒收、PG 原生去重与缺失 build 标记、发布失败占位回滚、`stat_object` 核验与跨主机顺位切换/超期补偿、JobCompletionReport 欠账清算与防 2 分钟去重 ACK、毒丸 `term()` / 瞬态错 `nak()`）；
- 运行 `tools/dev/check_pr_migrate.py` 验证空库迁移与 `downgrade/upgrade` 一致性，以及 `scripts/run_gates.py` 全部静态门禁（`ruff`、`layering`、`orphan-models`、`alembic-head`、`alembic-immutability`、`env-inventory`、`env-key-drift`、`sync-db-ratchet`、`gov-surface`、`ip-leak`）。

## Revisit

- 竖切 3 单元 `V2-S3-U3`（Stage 6 根任务树三维结束投影与双平台统一 JIRA 交付引擎）将直接只读聚合本单元落库的 `v2_job_stream_state` 与 `v2_log_occurrence` 事实表，并在同一事务体系内新增 `v2_delivery_package` 表。
- 竖切 3 单元 `V2-S3-U5` 将在 `8.31` 预演宿主机（双真机 MTK + UNISOC + 真实 NATS JetStream + SeaweedFS 4.57）上对 `V2-S3-U1` Go Agent 与本单元控制面消费器执行真实跨机端到端联调验收。
