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
   - `ingest_collector_health` 拒绝旧 `execution_epoch` / 乱序回退心跳，非 `OK` 状态立即经 EventHub 发出 `v2.collector.health_alert` 显性告警（根治 `#3786`）；告警态下同 `stream_seq` 的旧 `OK`（`last_poll_ok` 未严格推进）一律拒收，防止乱序/重投静默熄灭告警；
   - `ingest_log_occurrence` 幂等落库后为无活跃代表的问题组原子抢占代表槽位，事务提交后离线签发 `ObjectRole.EVIDENCE`（`runs/<root_run>/evidence/...`）预签名 PUT URL 并向 `stp.commands.host.<enc_host>.upload_grant` 下发授权；NATS 发布瞬态失败自动回滚 `GRANTED → NONE` 防孤儿占位；
   - `ingest_upload_receipt` 采用无锁两阶段核验（绝不持 PG 行锁跨网络调对象存储），并强制校验回执 `execution_epoch` / `lease_fencing_token`（ADR-0074 D5.1）：旧代次失败回执不得打翻当前活跃代表；确定性失败或缺失立即释放部分唯一索引槽位并顺位切换；`reconcile_expired_representative_grants` 对批量发布逐条隔离异常，单条 NATS 失败不遗弃同批其余候选；
   - `ingest_job_completion` 实现 `07-execution-protocol §1` 摘要幂等/冲突检测、零值与陈旧租约围栏；**禁止** `UNKNOWN` 隐式 `UNKNOWN→RUNNING→COMPLETED`（须先 `JobResumeRequest/Response`，ADR-0074 D5.2）；已终态作业的旧代次冲突重投优先回 `STALE_EPOCH_OR_LEASE` 而非 `PAYLOAD_CONFLICT`；回发 `JobCompletionAck` 强制使用单次唯一 `Nats-Msg-Id`；同代次乱序迟到的 `LogOccurrenceSummary` 在终态后仍可幂等吸收对齐水线（ADR-0076 D3.2）。
3. **Lifespan 安全接线与配置（`backend/core/settings/v2_infra.py`、`backend/main.py`）**：
   - 新增 `LogFunnelV2Settings`（5 项 `STP_V2_LOG_FUNNEL_*` 配置，默认关闭），并在 `main.py` lifespan 中确保在 `connect_nats_bus()`、`start_event_hub()` 与 `init_object_store()` 之后启动 `V2LogFunnelConsumer`（使用 `ConsumerConfig(filter_subjects=FUNNEL_FILTER_SUBJECTS)` 过滤非漏斗噪声，毒丸 `term()`、瞬态错 `nak(delay=2.0)`），停机时先停消费器再关闭总线与对象存储。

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
