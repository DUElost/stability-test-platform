# ADR-0076：V2 全网 Agent 零挂载、15.4 单节点对象存储与单轨实时日志漏斗

- 状态：**Accepted** v1.2（2026-12-09 Owner 定型「15.4 存储机本机单节点 S3 对象存储 + 全网 Agent 零挂载 + 单轨实时日志漏斗」，2026-12-10 v1.1 修订：因 MinIO 社区版下架 `dl.min.io`（HTTP 410 Gone）与公开容器镜像，经 `8.31` 同口径 HDD 实测与 `kill -9` 混沌验证后，D1 首选服务端定为 Apache-2.0 单二进制 **SeaweedFS `4.57+`（`weed mini`）**，RustFS `1.0.7` 保留为备选，协议层严格标准 S3 SigV4，并记录 `8.31` 预演先行路径与运行调优/扩展边界；2027-01-01 v1.2 增补：依 Owner 8251615848 裁定登记 4C 自定义产物原始字节直传豁免与用户态只读列举/预签名下载契约（D6））
- 优先级：P0
- 目标里程碑：M8
- 日期：2026-12-10
- 版本记录：
  - v1.0（2026-12-10）：初版定稿，确立全网 Agent 取消 NFS/CIFS 挂载、15.4 存储机本地物理盘部署单节点对象存储、端侧单 Reconciler 基线冻结与 `collector_health`、PG 原生去重 + 预签名 HTTP PUT 代表直传、15.4 同机本盘 B 段导出至 SMB 共享，以及物理淘汰 `CURRENT`/`extract_task`/Watcher 文件拉取。
  - v1.1（2026-12-10）：2026-12-10 实测确认 MinIO 社区版 `dl.min.io` 返回 `410 Gone` 且 Docker Hub / Quay 公开镜像已下架、仓库已归档只读；经 `8.31` 机械硬盘同口径跨机对照实测（SeaweedFS `4.57` `weed mini` vs RustFS `1.0.7`：8 路并发 PUT `110.3 MiB/s` vs `34.4 MiB/s` 快 3.2×，2 GiB 单流 PUT `102.7 MiB/s` vs `55.1 MiB/s` 快 1.86×，双方均通过 `kill -9` 写中强杀 3/3 锚点完整且零脏对象门槛），结合 SeaweedFS 上游 `Discussion #9259`（`weed mini` 单节点 S3 生产适用性与内置 maintenance worker）与 `PR #11384`（`-s3.readerCacheSizeMB` 默认保持 `0` 无界规避 4.47 读放大回归），将 D1 首选服务端修订为 **SeaweedFS `4.57+`（`weed mini`，CVE-2026-58372 已于 `4.34+` 修复）**，RustFS 保留为备选，并登记 Owner 2026-12-10 裁定的「先在独立空载宿主机 8.31 预演，验收后再切 15.4」实施路径；四桶语义、零挂载、本地原件保护与 B 段导出不变量保持不变。
  - v1.2（2027-01-01）：依 Owner `8251615848` 裁定（批次 `#4767` v1.2 / 子单 `#4769`），新增 D6：登记 `stp-custom-artifacts` 4C 自定义产物原始文件直传豁免（`UploadFileRaw`，`zstd_verified=false`）、IPC 与产物目录隔离、以及登录态（含非 admin）用户态只读列举与预签名下载契约（`plan_run_id` 键前缀围栏、200/503 脱敏降级与 `attachment` 响应头）。ADR-0059 规则句约定继续适用于本版新增条款。
- 决策者：Owner（2026-12-09 架构裁决、2026-12-10 8.31 预演与双候选实测拍板）；起草：Antigravity（本地工作面）
- 标签：对象存储, S3, SeaweedFS, 零挂载, 日志漏斗, 去重, V2宪章
- 归属域：semantic-ownership center-storage-model
- 关联：
  [`2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)（§5.2、§8、§9.2、§10.2）；
  [ADR-0025](./ADR-0025-phase4-architecture-alignment.md)、[ADR-0028](./ADR-0028-device-log-event-and-continuous-upload.md)、[ADR-0032](./ADR-0032-unisoc-mtk-parallel-dedup-pipelines.md)、[ADR-0062](./ADR-0062-device-log-dedup-before-upload.md)（由本 ADR 替代其挂载、双轨与 `CURRENT` 路径条款，并完整继承 ADR-0062 I1 幂等发生事实模型）；
  [ADR-0056](./ADR-0056-terminal-fact-layer.md)（长期发生事实层，完整继承）；
  [ADR-0073](./ADR-0073-v2-six-stage-workflow-and-execution-model.md)、[ADR-0075](./ADR-0075-v2-go-agent-and-privilege-runtime.md)、[ADR-0077](./ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)。

---

## 1. 背景

现行设备日志与存储链路集中了生产最严重的三类故障源：

1. **78+ 主机内核态 NFS/CIFS 挂载灾难**：网络抖动即触发内核 hard mount D 态不可杀进程，引发主机失联、挂载漂移（`#4109`）、权限冲突（`#4396`）与 CIFS 拷贝 300s 超时（`#4102`）；
2. **多源重复采集与旧日志污染**：`JobSession.__enter__` 在刷机/前置前过早启动采集致旧 dump 占 57%–96%（`#3936`/`#4033`）；`DeviceLogWatcher` 与 Reconciler 双拉目录（`#3898`）；权限失败静默致盲（`#3786`）；`JobLogSignal` 与 `DLE` 双口径互斥（`#3886`）；
3. **`CURRENT` 全量上送与低效后处理**：`CURRENT` 路径曾失控上送 473 GB 且漏扫 HddSpill（`#4418`），控制面再用全局单 `flock` 调 Python 3.7 CLI 串行合并中间 `.xls`（`#3328`），叠加 `extract_task` 二次跨网拷贝耗时 10–30 分钟（`#4101`）。

Owner 于 2026-12-09 拍板在 **15.4 存储机本机部署单节点 MinIO** 并彻底消灭全网 Agent 挂载。

---

## 2. 决策

> 以下 D1–D5 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 全网 Agent Host 彻底零挂载与 15.4 本机对象存储拓扑

1. V2 全部 Linux Agent Host 必须彻底取消对中心存储的任何 NFS / CIFS 挂载；Agent 对固件包、工具包、代表日志与自定义产物的全部跨机传输必须走标准 **HTTP/HTTPS 预签名 URL**（`GET`/`PUT`，带流式 `zstd` 压缩与 `SHA256` 校验，具备超时可控与断点重试能力）。
2. 平台必须在 **15.4 存储机本机本地物理盘**部署轻量 **单节点 S3 兼容对象存储服务**（`stp-object-store.service`，首选实现采用 Apache-2.0 单二进制 **SeaweedFS `4.57+` `weed mini` 模式**，RustFS `1.0.7` 保留为备选；协议层仅依赖标准 S3 SigV4 预签名与 Bucket Lifecycle，不绑定特定服务端实现；竖切 1–3 预演阶段必须先在独立空载宿主机 8.31 完成全链路验收，不得提前改动 15.4 现网盘），划分四个专用存储桶：
   - `stp-firmware`：不可变版本固件包；
   - `stp-tools`：不可变厂商刷机/扫描工具包与自定义脚本包；
   - `stp-evidence`：每问题代表证据 `zstd` 归档（含原始异常目录与解压关键摘要）；
   - `stp-custom-artifacts`：阶段 4C 自定义脚本产物（配置自动生命周期 TTL，默认 14 天）。
3. 运维部署层必须将 15.4 上对象存储的数据目录（如 `/var/lib/stp-object-store` 或带配额的 `/home/stp-object-store`）与现网对外暴露的 15.4 SMB 共享目录（`/home/jxtinno`）严格物理隔离，不得指向同一目录，确保现网 QA 与厂商 JIRA 消费路径零破坏。
4. 运维部署层配置 SeaweedFS `weed mini` 时必须遵守以下运行基线与扩展边界：
   - 版本基线必须不低于 `4.57`（覆盖 `CVE-2026-58372` 修复版本 `4.34+`）；
   - 内存限顶必须通过 `GOMEMLIMIT=1GiB` 控制 Go 堆总量，**不得**预设 `-s3.readerCacheSizeMB=256`（须保持上游 `PR #11384` 默认 `0` 无界，避免高并发 S3 GET 触发 4.47 读放大回归；若后续观测到真实内存压力确需启用共享缓存预算，建议从 `≥768 MiB` 起步并必须同步监控 S3 GET p95 延迟，一旦劣化必须回退为 `0`）；
   - 卷与回收建议采用 `-master.volumeSizeLimitMB=1024 -master.garbageThreshold=0.1 -volume.max=0`，配合 `weed mini` 内置 maintenance worker 自动完成 Vacuum 物理空间回收；
   - 当未来出现多 master 高可用需求或单机 CPU/磁盘成为瓶颈时，平台必须从单机 `weed mini` 迁移至 `weed master / volume / filer / s3` 分离部署模式。
5. 控制面必须仅负责鉴权、元数据记账与签发短时效预签名 URL（默认 TTL ≤900s，指向对象存储节点内网地址），大文件字节流不得绕经控制面网卡与磁盘。

### D2 端侧单轨采集：基线水线冻结与显性健康观测

1. V2 执行引擎必须在「阶段 2 测试前置完成 → 阶段 3 测试启动点火前」才启动 4B 日志采集器，并在此刻强制冻结设备既有日志目录基线水线（仅采集水线之后的新增异常事件，根治 `#3936`/`#4033`/`#4078`）。
2. 平台必须废除 `DeviceLogWatcher` 拉取文件支路，确立每平台（MTK / UNISOC）唯一 Reconciler 单采集者模型；`inotifyd`（若启用）仅可以作为零 I/O 唤醒信号，不得拷贝或命名事件目录（根治 `#3898`/`#3789`）。
3. 端侧采集器必须持续上报显性 `CollectorHealthReport`（必须携带 `execution_epoch`、`lease_fencing_token`、`stream_seq` 与 `ok / permission_denied / storage_full / tool_missing / error` 状态），任何拉取或权限失败必须立即显性告警，不得静默吞错致盲（根治 `#3786`）；控制面必须拒绝任何旧 `execution_epoch` 的迟到健康上报，防止历史采集器消息污染当前作业收敛判断。
4. **本地原件保护护栏（完整继承 ADR-0062 I4）**：全量原始异常目录必须首先落在 Agent 本地 HDD 缓冲；在「对应代表归档经对象存储 `stat_object` 与 `SHA256` 核验确认落盘，或对应发生已确认归并至已核验代表且保留期 `N` 天到期」之前，5C 清理与本地回收协程**不得**删除本地原件目录。

### D3 实时摘要流、日志流完成水线、PG 原生去重与代表直传

1. Agent 端本地完成异常拉取与扫描解析后，必须经 NATS JetStream（`STP_EVENTS`）向控制面实时推送 ~2 KB 的结构化 `LogOccurrenceSummary`（必须携带 `execution_epoch`、`lease_fencing_token`、单作业单调递增 `stream_seq`、`platform`、`build_version`、`serial`、`occurrence_key`、`issue_signature`、`risk_level`、`event_dir_name` 与 `collector_health`，根治 `#4417`）。
2. **显式日志流完成水线与迟到重投收敛**：作业结束执行 `5B` 尾段收取排空本地日志队列后，Agent 必须在唯一终态 `JobCompletionReport` 中显式声明 `log_stream_final_seq`、`log_occurrence_count` 与 `log_stream_complete`；控制面阶段 6 日志收敛门禁必须以「全部主/子作业已达终态 + NATS `STP_EVENTS` 消费水位达到各作业 `log_stream_final_seq` 且有效代次发生计数对齐 + 无未解决 `collector_health` 盲态 + 选定代表全部核验落盘」作为 `CONVERGED` 判据，不得仅凭静默等待时间推断收齐；任何迟到重投的重复摘要按 `occurrence_key` 幂等吸收，旧代次消息直接丢弃。
3. 控制面必须将发生事实直接幂等落入 PostgreSQL 长期事实表（完整继承 ADR-0056 与 ADR-0062 I1），按 `(platform, build_version, issue_signature)` 在 DB 层原生实时完成去重计数（真实 `Count` 与 `DeviceCount`）与观测统一（废止 `JobLogSignal` vs `DLE` 双口径互斥 `#3886`）。
4. 控制面必须仅对每个去重问题选定 1 份代表发生（支持代表上传失败时自动顺位切换候选发生），并经 NATS 下发携带 `(execution_epoch, lease_fencing_token)` 的 `RepresentativeUploadGrant`（含对象存储预签名 PUT URL）；Agent 必须边打包边 `zstd` 压缩并携带 `SHA256` 直传对象存储，完成后经 `RepresentativeUploadReceipt` 与 `complete-upload` 校验对象元数据确认落盘，将跨网传输体积压缩 **96% 以上**。

### D4 15.4 同机本盘 B 段受控导出至 SMB 共享

1. 工程师在平台确认 A 段冻结预览包（`PENDING_EXPORT`，详见 ADR-0077）后触发 B 段导出时，控制面必须通过 15.4 本机导出执行器直接读取同机对象存储 `stp-evidence` 代表对象，在 **15.4 本机本地磁盘**完成 `SHA256` 复核、解压/落盘代表目录并发布终稿 JIRA `.xls` 与 `export_receipt.json` 至指定 15.4 SMB 共享子目录（零跨网拷贝，零控制面单 `flock` 瓶颈 `#3328`）。
2. 15.4 SMB 共享出口目录结构与 `.xls` 格式必须保持对现有下游 QA 团队与厂商 JIRA 工具 100% 零改动兼容。

### D5 明确退役清单（停止打补丁）

完成 MTK + UNISOC 双平台 V2 单轨切量验收后（竖切 3 收口），实施者必须物理下线并删除：

1. `CURRENT` 日志全量上送路径与 `extract_task` 二次拷贝任务（根治 `#4418`、`#4101`–`#4103`）；
2. `DeviceLogWatcher` 文件拉取代码与双口径计数兼容分支；
3. 控制面全局单 `flock` 调用外部合并 CLI 生成中间 `.xls` 的旧路径；
4. 全部 Agent Host 上的中心存储 NFS / CIFS 挂载配置。

### D6 4C 自定义产物原始直传豁免与用户态只读访问（v1.2 增补，Owner 8251615848 裁定）

> 本节规则句遵循 ADR-0059 写作约定。

1. Agent 对存储桶 `stp-custom-artifacts` 中键位于 `custom-artifacts/{plan_run_id}/jobs/{job_id}/steps/{step_key}/{rel_path}` 下的阶段 4C 自定义产物，可以不经 `zstd` 压缩而以原始文件字节流直传（`UploadFileRaw`）。
2. Agent 经 `UploadFileRaw` 上传 4C 自定义产物时，提交上传确认（`CompleteUpload`）的 `zstd_verified` 必须为 `false`。
3. 第 1 条豁免仅适用于 `stp-custom-artifacts` 桶内上述前缀下的阶段 4C 自定义产物；D1 第 1 条与 D3 第 4 条对其他对象与代表证据归档的 `zstd` 压缩要求保持不变。
4. Agent 经 `UploadFileRaw` 上传时，必须仅上传普通文件（拒绝符号链接与目录，拒绝点文件及 `.tmp`/`.part`/`.new` 结尾文件）。
5. Agent 经 `UploadFileRaw` 上传的文件大小必须在 `1B..max_upload_bytes` 范围内，并必须按 64 KiB 流式计算 `SHA-256`、校验实际读取字节数等于声明大小（`.hprof` 内容类型使用 `application/octet-stream`，文本使用 `text/plain; charset=utf-8`）。
6. Agent 必须在 `CompleteUpload` 返回 `verified=true` 后，才把对应对象的 `(rel_path, size, mtime_ns)` 记入已核验上传状态。
7. Agent 必须将 `$STP_LOG_DIR/custom_4c_events.jsonl` 仅作为同一 `(job_id, epoch)` 内的进程间通信文件使用，不得将其上传至对象存储。
8. 4C 自愈脚本必须把自愈事件产物写入 `$STP_CUSTOM_ARTIFACT_DIR/freeze_recovery_events.jsonl` 并按 4C 产物上传；`STP_CUSTOM_ARTIFACT_DIR` 只能注入 `WORKFLOW_STAGE_LOOP_4C_CUSTOM` 步骤。
9. 实施者必须将 `STP_CUSTOM_ARTIFACT_DIR` 保持在脚本包 `capabilities.json` 的保留环境键集合（`RESERVED_ENV_KEYS`）内，脚本包声明不得覆写该键。
10. 控制面必须向登录用户（含非 admin 角色）提供 `GET /api/v2/plan-runs/{plan_run_id}/custom-artifacts` 与 `GET /api/v2/plan-runs/{plan_run_id}/custom-artifacts/download-url` 两个只读端点。
11. 控制面在上述两个端点中必须仅使用异步数据库会话，并必须经 `asyncio.to_thread` 卸载同步对象存储 SDK 调用；不得引入同步数据库会话。
12. 控制面在列举 4C 自定义产物时必须将 S3 前缀固定为 `custom-artifacts/{plan_run_id}/`（指定合法 `job_id` 时固定为 `custom-artifacts/{plan_run_id}/jobs/{job_id}/`）。
13. 控制面在列举端点收到不属于该 `plan_run_id` 的 `job_id` 时必须返回 HTTP 404（错误码 `V2_JOB_NOT_FOUND`），收到越界分页参数时必须返回 HTTP 422。
14. 控制面在签发 4C 自定义产物下载 URL 时必须强制校验 `plan_run_id` 键前缀围栏：非法键返回 `400 INVALID_OBJECT_KEY`，非 `custom-artifacts/` 前缀返回 `403 OBJECT_KEY_PREFIX_FORBIDDEN`，跨 `plan_run_id` 键返回 `403 OBJECT_KEY_RUN_SCOPE_MISMATCH`。
15. 控制面在签发 4C 自定义产物下载 URL 时必须先调用 `stat_object` 确认对象存在（不存在返回 HTTP 404），并必须在 `response-content-disposition` 响应头参数中传入经防 CR/LF/引号注入清洗的 `attachment; filename="<safe>"`，文件名清洗不得改变下载对象内容字节。
16. 控制面在 V2 或对象存储开关关闭时，必须让列举端点返回 HTTP 200 且 `v2_enabled=false`（零 S3 访问），并必须让 `download-url` 端点返回 HTTP 503 脱敏错误。
17. 控制面在 S3 异常时，必须让列举端点返回 HTTP 200 且 `degraded=true`、`degraded_code="V2_OBJECT_STORE_UNAVAILABLE"`，并必须让 `download-url` 端点返回 HTTP 503 且错误码为 `V2_OBJECT_STORE_UNAVAILABLE`。
18. 上述两个端点的降级响应与错误响应均不得包含底层异常字符串、对象存储 endpoint、桶名或内网 IP；列举响应的每个条目必须仅包含 `object_key`、`filename`、`job_id`、`step_key`、`rel_path`、`size_bytes`、`last_modified`、`etag`。
19. 前端与用户态调用方获取 4C 产物列表或下载地址时，不得复用仅 `X-Agent-Secret` 鉴权且缺少 `plan_run_id` 围栏的 `/api/v2/artifacts/presign-download`。
20. 监控聚合读取阶段 4C 状态时必须将 KV `job4c.<job_id>` 与 `v2_job_stream_state.metrics_json["custom_4c"]` 合并为强类型模型（仅 `last_metrics` 字段可以承载开放键值字典，其余字段必须为强类型标量或强类型列表/映射）。
21. 监控聚合在作业运行中且 KV 与 PG 同为当前 `execution_epoch` 时必须取 `updated_at_unix_ms` 较新者；在作业终态、KV 跨 `execution_epoch`、KV 缺失或 KV 读取异常时必须回退同 `execution_epoch` 的 PG `custom_4c`，且不得因 KV 异常返回 HTTP 5xx。
22. 控制面在 `verify_completed_upload` 成功核验 `CUSTOM_ARTIFACT` 角色对象且 WS V2 开关开启时，可以向房间 `plan_run:{plan_run_id}` 推送 `v2.custom_artifact.uploaded` 事件；载荷必须严格包含 `plan_run_id`、`job_id`、`object_key`、`size_bytes`、`uploaded_at_unix_ms`，推送失败只能记录告警日志，不得使上传确认失败。

---

## 3. 备选方案与权衡

- **备选 A（把对象存储部署在控制面主机）**：不采用。会与控制面抢占磁盘容量、I/O 与网卡带宽，且 B 段导出到 15.4 SMB 仍需二次跨网拷贝。
- **备选 B（保留 Agent 挂载并继续打补丁加固 CIFS）**：不采用。Linux 内核态网络文件系统在 78–150 节点弱稳态环境下存在固有的 D 态挂死与挂载漂移风险，属于架构级硬伤。
- **选定方案（15.4 本机单节点 S3 对象存储 + 全网 Agent 零挂载，先 8.31 预演后 15.4 切量）**：彻底根除内核挂载挂死；固件下发与代表日志直连对象存储大容量盘，控制面零大文件流量；B 段导出在 15.4 同机本盘秒级完成，下游零感知；首选服务端经 8.31 实测定为 Apache-2.0 单二进制 **SeaweedFS `4.57+`（`weed mini`）**（机械盘 8 路并发写 110.3 MiB/s 为 RustFS 的 3.2×，十年生产背书且通过 `kill -9` 完整性门槛），RustFS 保留为备选，协议层标准 S3 SigV4 零绑定。

---

## 4. 影响与修订边界

- **替代的既有条款**：替代 `ADR-0025`（中心存储三阶段挂载模型）、`ADR-0028`（`CURRENT` 全量上送）、`ADR-0032`（Watcher 并列拉取）及 `ADR-0062` 中依赖 NFS/CIFS 挂载与 `CURRENT` 过渡双轨的条款。
- **完整继承**：继承 `ADR-0056` 与 `ADR-0062` I1 的发生幂等身份模型、`S/A/B` 风险分级（`ADR-0045`）与基线去重策略。

---

## 5. 落地与验证

- **竖切 1（`V2-S1`）**：落地 `backend/core/object_store.py`、`/api/v2/artifacts/*` 预签名接口、`deploy/dev/docker-compose.v2.yml` 隔离双容器验收与 `deploy/staging-v2/`（8.31）/`deploy/storage-154/`（15.4）`stp-object-store.service` 部署规范；
- **竖切 3（`V2-S3`）**：上线端侧单轨实时摘要上报 + PG 原生去重 + 15.4 同机本盘 B 段导出，双平台验收后物理拆除全部 Agent 挂载与 `CURRENT`。

---

## 6. 关联实现与文档

- 总纲设计：[`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)
- 15.4 部署模板：`deploy/storage-154/`（竖切 1 交付）
- 交付引擎契约：[ADR-0077](./ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)
