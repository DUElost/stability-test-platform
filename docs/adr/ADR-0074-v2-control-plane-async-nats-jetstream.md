# ADR-0074：V2 控制面纯异步单连接池与 NATS JetStream 一体化架构

- 状态：**Accepted** v1.1（2026-12-09 Owner 定型 `PG + NATS JetStream` 极简双基础服务架构，2026-12-10 初版定稿；2026-12-21 v1.1 修订：依 `#4576` Owner 裁定，将 Redis / SAQ / APScheduler / `python-socketio` 与过渡同步连接池的物理退役后移至生产 V1→V2 切换后的独立退役里程碑，确立 `V2-S4` 现网 V1 零影响与 `15.201` 预演边界）
- 优先级：P0
- 目标里程碑：M8
- 日期：2026-12-10
- 版本记录：
  - v1.0（2026-12-10）：初版定稿，确立控制面 `PostgreSQL + NATS JetStream` 双基础服务、单异步 `asyncpg` 连接池收敛路线、高频遥测 NATS KV 卸载、零同步 RPC 纯异步准入及作业恢复单调 `Execution Epoch` 契约。
  - v1.1（2026-12-21）：依 Owner 2026-12-21 裁定与批次 `V2-S4` `#4576` v1.2 修订 D1.1 与 §5——将 Redis、SAQ、APScheduler 轮询 reconciler、`python-socketio` 与过渡同步连接池的物理退役由竖切 4 后移至「整套 V2 开发验收完成并完成生产 V1→V2 切换后」的独立退役里程碑（闭合 `docs/governance/transitions.json` `v2-nats-redis-coexistence` 出口锚 `adr:ADR-0074#D1` 一致性），明确 `V2-S4` 保持现网 V1 零影响、仅在 `15.201`（原 `8.31`）预演。
- 决策者：Owner（2026-12-09 裁决拍板、2026-12-21 `#4576` v1.1 修订裁决）；起草：Antigravity（本地工作面）；v1.1 修订：Claude Code（批次 `V2-S4` U0）
- 标签：控制面, NATS JetStream, 连接池, 准入队列, V2宪章
- 归属域：semantic-ownership control-plane-split
- 关联：
  [`2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)（§9.3 板块 0、§10.2–§10.5）；
  [ADR-0001](./ADR-0001-control-plane-and-agent-architecture.md)（控制面与执行面分层）；
  [ADR-0004](./ADR-0004-heartbeat-driven-host-device-liveness.md)、[ADR-0018](./ADR-0018-infrastructure-layer-framework-adoption.md)、[ADR-0026](./ADR-0026-plan-execution-scaling.md)、[ADR-0027](./ADR-0027-control-plane-horizontal-scaling.md)、[ADR-0047](./ADR-0047-db-pool-and-connection-capacity.md)（由本 ADR 在 V2 路径修订或分阶段替代）；
  [ADR-0042](./ADR-0042-settings-convergence-and-bare-read-boundary.md)（分域配置读取收敛，完整继承）；
  [ADR-0073](./ADR-0073-v2-six-stage-workflow-and-execution-model.md)、[ADR-0075](./ADR-0075-v2-go-agent-and-privilege-runtime.md)、[ADR-0078](./ADR-0078-v2-frontend-openapi-ws-and-workbench.md)。

---

## 1. 背景

现行控制面存在五项耦合瓶颈，是生产高频 503、准入全局停摆与多实例受限的根因：

1. **双 SQLAlchemy 连接池耗尽槽位**：`backend/core/database.py` 同时维护 sync 与 async 两份连接池（默认合计 80 连接），69 个后端文件仍经同步 `SessionLocal` / `get_db` 访问 PG，极易触顶 503（`#4259`）或阻塞事件循环（`#3403`）；
2. **高频心跳持续写爆 PG**：78–150 台主机每 15s 上报 2,000–3,750 台设备的瞬时状态直接落 PG，与业务事务争抢连接与行锁；
3. **中间件栈沉重且多实例受限**：同时运行 Redis + SAQ + APScheduler（13 个周期扫库 reconciler）+ `python-socketio` + PG advisory lock 选主，控制面重启时全部 Agent 断连重连风暴，水平扩展还需维护粘性会话与多套注册表；
4. **准入期同步网络 RPC 持锁停摆**：`plan_admission_task` 在 PRECHECK 阶段向目标主机同步扇出 `verify_scripts` RPC，单机无响应即拖垮整批准入（`#4397`、`#3422`）；
5. **无代次恢复态振荡**：503 抖动与设备失活混为一谈，产生同作业双 worker 自毁（`#4253`）与 `UNKNOWN↔RESUME` 永不收敛（`#4278`）。

Owner 于 2026-12-09 裁定 V2 控制面收束为 **`PostgreSQL + NATS JetStream`（消息 + 队列 + KV 一体）** 极简架构。

---

## 2. 决策

> 以下 D1–D5 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 控制面基础设施收敛为 `PostgreSQL + NATS JetStream`

1. V2 控制面必须将基础运行时服务收敛为 **PostgreSQL**（持久化事实与事务）与 **NATS JetStream**（消息总线 + 持久化队列 + KV 瞬时态一体）两项核心服务；过渡期内 Redis 仅作为 V1 SAQ / 兼容注册表保留，整套 V2 开发验收完成并完成生产 V1→V2 切换后，平台与运维团队必须在独立退役里程碑彻底退役 Redis、SAQ、APScheduler 轮询 reconciler 与 `python-socketio`。
2. 控制面必须在 `backend/core/nats_bus.py` 维护幂等拓扑初始化，固定划分以下 JetStream Stream 与 KV Bucket：
   - **Streams**：`STP_EVENTS`（Agent/设备状态边与实时日志摘要流）、`STP_JOBS`（准入与终态异步任务工作队列，替代 SAQ）、`STP_COMMANDS`（控制面下发给 Agent 的有界指令与中止流）；
   - **KV Buckets**：`device_presence`（设备/主机瞬时在线态与遥测，TTL 45s）、`host_capabilities`（主机脚本/工具包摘要与硬件能力声明）、`job_progress`（单机作业六阶段实时进度）、`rate_limits`（全局刷机/传输并发许可与限流状态）。
3. 运维部署层必须为控制面 `nats-server.service` 配置有界内存与本地 JetStream 磁盘上限，不得放任无界积压撑爆控制面宿主机磁盘。

### D2 单异步 `asyncpg` 连接池收敛（修订 ADR-0047）

1. 控制面终态必须仅保留单一异步 `asyncpg` 连接池（`DB_POOL_ENGINES=1`，默认单实例总上限 ≤30 连接），同步 SQLAlchemy 连接仅可以保留于 Alembic 离线迁移 CLI；实施者不得在任何新增 API 路由或后台服务中引入同步 `SessionLocal()` 或 `Depends(get_db)`。
2. 过渡期（竖切 1）必须分两步无痛收敛并保持 ADR-0047 启动期连接预算硬门禁（`tools/dev/check_db_pool_budget.py`）持续 fail-closed：
   - **第一阶段（非对称池拆分）**：拆分异步池（默认 `20+10=30`）与过渡同步池（默认 `5+5=10`），立即将单实例总预算从 80 降至 40；
   - **第二阶段（清零退役）**：分批迁清存量 69 个同步 DB 文件后，移除运行期同步引擎并将 `DB_POOL_ENGINES` 降至 `1`，同步增加静态门禁防止回流。

### D3 高频遥测迁入 NATS KV 与边缘触发写 PG（修订 ADR-0004）

1. 控制面处理心跳与实时遥测时，必须将高频易变字段（`last_seen`、电量、温度、磁盘水位、ADB 连接态、主机能力摘要）写入 NATS KV，不得每次心跳无条件执行 PG `UPDATE`。
2. 控制面必须仅在检测到结构性状态边变更（新设备首见、`ONLINE ↔ OFFLINE` 状态翻转、设备跨主机迁移、软件版本/机型变化或退役设备异常心跳）时，经 `AsyncSessionLocal` 执行一次短事务落库 PG，目标将常规巡检态 PG 写 QPS 降低 **95% 以上**。
3. 设备离线检测必须逐步由 NATS KV `device_presence` 键 TTL 过期 Watch 事件驱动，取代定时全表扫描 `session_watchdog`。

### D4 零同步 RPC 纯异步准入（修订 ADR-0026）

1. 控制面 V2 准入器（`backend/services/admission_v2.py`）在 `PRECHECK` 阶段**不得**向任何 Agent 发起同步网络 RPC（废止同步 `verify_scripts` 与同步 SFTP 推脚本阻塞，`#4397`/`#3422`）。
2. V2 准入器必须仅从 NATS KV `host_capabilities` 与 PG 异步事务中核验主机就绪态；遇到缺包/版本落后主机时，准入器必须发布异步同步指令事件并按 ADR-0026 不变量 ④ 将 `PlanRun` 写回 `QUEUED`（附显式 `queue_blockers` 与退避时间），单次准入尝试必须施加有界墙钟上限（默认 ≤15s）。
3. 阶段 B 落单事务必须继续保持 `Host` → `Device` 稳定行锁序，在单次短异步事务内完成设备复核、租约签发与作业物化。

### D5 单调 `Execution Epoch`、有界 `Resume` 恢复与全链路防旧代次污染

1. 每次作业派发与受控恢复必须携带严格递增的 `execution_epoch` 与 `lease_fencing_token`（ADR-0019）；所有有状态作业消息（含 `StageDispatchCommand`、`LaunchReceipt`、`StageProgressEvent`、`AbortCommand`、`JobCompletionReport`/`JobCompletionAck`、`CollectorHealthReport`、`LogOccurrenceSummary`、`RepresentativeUploadGrant`/`RepresentativeUploadReceipt`）必须强制携带 `(execution_epoch, lease_fencing_token)`，控制面与 Agent 必须直接拒绝或丢弃任何代次落后于当前租约代次的迟到重投消息（根治同实例双 worker 自毁 `#4253` 与旧采集器健康/日志污染当前收敛态）。
2. 传输层瞬时抖动（如 503 或 NATS 重连）必须通过客户端本地 Outbox、指数退避与 NATS JetStream 确认重投消化，不得触发无界 `UNKNOWN ↔ RESUME` 状态翻转；作业进入围栏态 `UNKNOWN` 后，Agent 必须先经 `JobResumeRequest` / `JobResumeResponse` 完成代次提升与租约续签恢复为 `RUNNING`，**不得**由 `UNKNOWN` 直接上报 `COMPLETED`（继承 `07-execution-protocol.md` §1）；超过有界恢复预算的失联作业必须确定性收敛至 `FAILED` 并走 ADR-0073 D5 归还链路（根治 `#4278`）。

---

## 3. 备选方案与权衡

- **备选 A（PG + Redis + gRPC，零新增中间件）**：不采用。虽无需新增进程，但控制面重启发版仍会引发 150 台 Agent 瞬时断连重连，且仍需长期维护 Redis + SAQ + APScheduler 多套并发与选主胶水。
- **备选 B（引入 Kafka + Redis + Etcd 重型集群）**：不采用。运维与内存开销远超内网单控制面宿主机定位，违背 V2「极简可维护」北极星目标。
- **备选 C（仿照 Go Agent 将 FastAPI 控制面整体重写为 Go / Rust）**：不采用（Owner 2026-12-30 锁定维持不变，详见 [`docs/governance/out-of-scope.md`](../governance/out-of-scope.md)）。V2 已将高频遥测卸载至 NATS KV、大文件直连对象存储、高频执行下沉至 Go Agent，控制面瓶颈在于存量同步 DB 文件（`#517`）与三代叠加历史代码（`#4689`），而非 Python 语言本身；整站重写会制造高昂停摆成本，若未来实测出现极热消费瓶颈仅考虑单点下沉独立 Go worker。
- **选定方案（PG + NATS JetStream）**：单二进制 ~20 MB 同时覆盖消息总线、持久化队列与 KV 实时态；控制面滚动重启时 Agent 与 NATS 长连接零中断；长期可物理移除 Redis、SAQ、APScheduler 与 `python-socketio`。

---

## 4. 影响与修订边界

- **修订的既有 ADR**：`ADR-0004`（心跳在线性改由 NATS KV + 边缘写 PG 承载）、`ADR-0018`（V2 队列与实时总线由 NATS JetStream + 原生 WS 接替，SAQ/APScheduler/SocketIO 标记过渡退场）、`ADR-0026`（准入零同步 RPC 化）、`ADR-0027`（NATS 原生无状态多实例扇出取代粘性会话与手工转发）、`ADR-0047`（废除「不合并双池」条款，收敛为单异步 `asyncpg` 池并保留预算硬门禁）。
- **配置与过渡登记**：新增 `backend/core/settings/v2_infra.py` 遵守 ADR-0042；所有 V1/V2 双轨切换开关登记入 `docs/governance/transitions.json`。

---

## 5. 落地与验证

- **竖切 1（`V2-S1`）**：落地 `nats_bus.py`、`telemetry_kv.py`、`admission_v2.py`、非对称连接池拆分与 69 文件异步收敛；通过 150 Host × 25 Device 模拟基准验证 PG 写 QPS 降幅 ≥95%、50 并发含断连主机准入 p99 <150ms 且零挂死；
- **竖切 4（`V2-S4`）**：保持现网 V1 零影响，全部实时链路与控制面健康验证在 `15.201`（原 `8.31`）预演场地完成，不触碰现网 V1 Redis/SAQ/APScheduler/SocketIO 路径；
- **独立退役里程碑（生产 V1→V2 切换完成后）**：整套 V2 开发验收完成并完成生产 V1→V2 切换后，物理移除 Redis、SAQ、APScheduler 轮询任务、`python-socketio` 与过渡同步连接池。

---

## 6. 关联实现与文档

- 总纲设计：[`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)
- 过渡登记簿：[`docs/governance/transitions.json`](../governance/transitions.json)
- 连接预算门禁：`tools/dev/check_db_pool_budget.py`
- 已裁定维持不变边界：[`docs/governance/out-of-scope.md`](../governance/out-of-scope.md)
