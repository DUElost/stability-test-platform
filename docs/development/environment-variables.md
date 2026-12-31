# 环境变量参考

> **最后更新**：2026-12-21
> **运维模板权威源**：`backend/.env.example`、`backend/agent/.env.example`、根目录 `.env.server.example`。  
> **代码侧完整读取清单**：见文末[附录](#附录运行时读取清单自动生成勿手改)（自动生成；漂移门禁比的是**语义列**——变量 / 默认 / 示例登记 / 类别，**不含「首个读取点」那一列的行号**，#737 / #2999）。  
> 本文其余章节只整理**常用/易踩坑**变量；模板未列的内部/开发变量以附录为准。

---

## 1. 控制平面（后端）

| 变量 | 说明 |
|------|------|
| `DATABASE_URL` | PostgreSQL（async 驱动用 `postgresql+asyncpg://`；同步去掉 `+asyncpg`） |
| `STP_DB_POOL_SIZE` / `STP_DB_MAX_OVERFLOW` / `STP_DB_SYNC_POOL_SIZE` / `STP_DB_SYNC_MAX_OVERFLOW` / `STP_DB_POOL_RECYCLE` / `STP_DB_POOL_TIMEOUT` | 连接池非对称容量（ADR-0074 D2 第一阶段）：异步主池默认 `20+10=30`、过渡同步池默认 `5+5=10`、`pool_recycle=1800`、`pool_timeout=2`。单实例合计 `30+10=40`（较旧对称池 80 减半）且受启动门禁 `check_db_pool_budget.py` 硬校验；`pool_timeout` 触顶即快失败（503 + `Retry-After`） |
| `STP_DB_POOL_INSTANCES` / `STP_DB_CONNECTION_RESERVE` | 连接预算门禁口径（默认 `1` / `8`）：控制面实例数乘子、以及「非应用连接 + 运维恢复」预留；由 `tools/dev/check_db_pool_budget.py` 消费（启动期硬门禁，ADR-0047 D1/D6） |
| `STP_DB_IDLE_IN_TX_TIMEOUT_MS` | 运行期引擎 PG `idle_in_transaction_session_timeout`（毫秒，默认 `30000`，#4259）：`asyncpg` 经 `server_settings`、`psycopg` 经 libpq `options` 在建连时下发为会话默认值；Alembic 独立 `NullPool` 迁移不受影响。运维设 `0` 时向 PG 下发 `0` 关闭该超时（应急回退）；设非法值、负值或大于 `2147483647` 的值时回退默认 `30000`。存量 `host_health_probe` 在 SSH 采集期间持未提交事务约 50–58s，运维在该探针短事务化修复上线前必须评估临时设 `0` 或调大（如 `120000`）以避免探针事务被掐断；长批事务的执行方可以在事务内显式 `SET LOCAL idle_in_transaction_session_timeout` 调整 |
| `STP_DB_LOCK_TIMEOUT_MS` | 运行期引擎 PG `lock_timeout`（毫秒，默认 `5000`，#4259）：下发路径与 `STP_DB_IDLE_IN_TX_TIMEOUT_MS` 相同；运维设 `0` 时向 PG 下发 `0` 关闭该锁等待超时（应急回退）；设非法值、负值或大于 `2147483647` 的值时回退默认 `5000`。该键只限制单次等锁时长，不限制 SQL 执行总时长；长等锁事务的执行方可以在事务内显式 `SET LOCAL lock_timeout` |
| `REDIS_URL` | SAQ broker；开启 `STP_SOCKETIO_REDIS_ADAPTER` 时兼作 SocketIO pub/sub（**不**存业务数据） |
| `STP_SOCKETIO_REDIS_ADAPTER` | `1`=挂载 `AsyncRedisManager`（多实例 room fan-out）；默认 `0`（ADR-0027 P3-2）。**启用前读 ADR-0027 清单第 6 条**：RunConsole 依赖功能的跨实例边界按 `STP_CONSOLE_REGISTRY` 状态区分（未启用时仍为单实例语义，#1114；启用后 `run_key` 互斥与 owner 登记跨实例生效，`read_log` 仍为 owner 本地限制，ADR-0027 v1.4） |
| `STP_SOCKETIO_REDIS_CHANNEL` | Redis pub/sub channel 前缀（默认 `stp-socketio`） |
| `STP_AGENT_SID_REGISTRY` | Agent `host_id` owner 登记；默认跟随 Redis adapter；`0`/`1` 可显式覆盖（ADR-0027 P3-3） |
| `STP_AGENT_SID_REGISTRY_TTL_SECONDS` | owner key TTL（默认 120） |
| `STP_CONSOLE_REGISTRY` | RunConsole 归属注册表：跨实例 `run_key` 互斥（fail-closed）+ owner 登记；默认跟随 Redis adapter；`0`/`1` 可显式覆盖（ADR-0027 P3-4，P1+P2+P3；`TESTING=1` 恒关） |
| `STP_CONSOLE_REGISTRY_TTL_SECONDS` | console 互斥/owner key TTL（默认 120，下限 30；续期间隔 = TTL/3） |
| `STP_CONSOLE_CONTROL_TICK_SECONDS` | console 控制 tick（消费取消请求；默认 1s，须小于取消等待窗） |
| `STP_CONSOLE_CANCEL_TTL_SECONDS` | 取消请求位/ack 的 TTL（默认 60，下限 10） |
| `STP_FIRMWARE_TRANSFER_MAX_HOSTS` | 控制面 Redis 固件源传输并发上限（默认 `2`，池 `firmware_nfs`；ADR-0064 D3 / B10 U3） |
| `STP_FIRMWARE_TRANSFER_PERMIT_TTL_SECONDS` | 单次传输许可 TTL（默认 `60`；持有者按 TTL/3 续期，崩溃未释放时到期自动回收） |
| `STP_JIRA_HANDOFF_EXPORT_ROOT` | Jira handoff B 段 15.4 本机导出根（默认 `/mnt/jxtinno-sonic`；#4199 B11-U3） |
| `STP_JIRA_HANDOFF_VENDOR_PATH_PREFIX` | 表单 `Path` 厂商机挂载前缀（默认 `/home/jxtinno/sonic_tinno`；映射回本机导出根做可达校验） |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_MAX_CONCURRENT` | 过渡期代表 `.DEC` 补解全局并发硬上限（默认 `1`，Settings 层 `le=1`；#4174 §5.3） |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_LOCK_DIR` | 跨进程 `flock` 锁目录（默认 `/tmp/stp-jira-handoff-dec-extract`） |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_WORK_DIR` | 过渡期代表 `.DEC` 补解隔离临时根目录（默认空即系统临时目录；生产建议指向与根盘/PG 隔离的独立数据盘，如 `/mnt/stp-aee/tmp-handoff-dec`） |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_NICE` | 过渡期补解子进程 CPU `nice` 值（默认 `15`，范围 `0–19`，`0` 关闭；与 `ionice -c 3` 联用，补齐 NVMe `[none]` 调度器下 `ionice` 无效缺口） |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_MIN_FREE_MB` | 补解前工作目录最低剩余空间门槛（默认 `512` MiB，`0` 关闭；不足时 fail-closed 返回 507） |
| `JWT_SECRET_KEY` | JWT 签名；生产必改 |
| `AGENT_SECRET` | Agent HTTP/SocketIO 共用密钥；与 Agent 侧一致 |
| `ENV` | `development` / `internal` / `production`。内网 HTTP 正式环境用 `internal`；HTTPS 才用 `production` |
| `AUTH_COOKIE_SECURE` / `AUTH_COOKIE_SAMESITE` | Cookie 策略。**强制面是 `production` 与 `internal` 两个**（`backend/core/security.py::PRODUCTION_LIKE_ENVS`，ADR-0024 v1.1）：`ENV=production` 必须 `AUTH_COOKIE_SECURE=1`；**两环境都**校验 SameSite 取值合法且拒绝 `none`。`internal`（无 TLS 内网部署）唯一豁免的是 Secure 本身——纯 HTTP 下 Secure cookie 会被浏览器丢弃，强制它等于必然拒启且无安全收益 |
| `STP_CSRF_ENABLED` | 浏览器 CSRF。`production` **与** `internal` 都**禁止显式关闭**：显式 `0`/`false`/`no`/`off` 会让进程拒绝启动（不是「告警后继续跑」） |
| `CORS_ORIGINS` | 前端 Origin 白名单（须与浏览器访问地址完全一致） |
| `STP_ALLOW_REGISTER` | 公开注册；生产默认关闭 |
| `STP_METRICS_AUTH_REQUIRED` | `/metrics` 鉴权（建议生产 `1`） |
| `STP_API_DOCS_ENABLED` | `/docs` `/redoc` `/openapi.json` 开关，缺省开；白名单 `1/true/yes/on` 为开、其余值一律关。控制面对公网开放前置 `0`（G22）；脚本客户端走 `/auth/token` bearer 不受影响 |
| `STP_ENABLE_INPROCESS_SAQ` | `1`=进程内 SAQ Worker；`0`=仅 producer（enqueue），需外部 worker 同队列消费（ADR-0026 P0） |
| `DEVICE_SNAPSHOT_INTERVAL` | 心跳硬件字段降采样间隔秒（默认 30） |
| `STP_HEARTBEAT_INTERVAL_BASE` / `_MIN` / `_MAX` | 控制面建议 Agent 心跳周期（随在线设备数缓增）。**同一批键名在两个进程里是两套默认值，必须分别读**：控制面 `backend/services/agent_host_heartbeat.py` 的模块级 `HEARTBEAT_INTERVAL_BASE/_MIN/_MAX` 用 `20 / 15 / 60` 算建议值（缓增后钳进该区间）；Agent 侧 `backend/agent/settings.py` 的 `stp_heartbeat_interval_min/_max` 另用 `10 / 120` 钳住**收到的**建议值。`backend/.env.example` 示例登记的是控制面那一组 |
| `STP_LOG_RATE_LIMIT_BASE` / `_MIN` | 控制面建议每 host `step_log` 行速率（随设备数收紧；ADR-0026 P2-2） |
| `STP_DASHBOARD_SUMMARY_PUSH_INTERVAL_SECONDS` | Dashboard 摘要 WS 合流推送间隔（默认 `1.0`；#2324） |
| `STP_UI_RATE_LIMIT_REQUESTS` | UI HTTP 限流桶（默认 `3000` /60s，`<= 0` 关闭；#2324 兜底保险丝） |
| `STP_AGENT_RATE_LIMIT_REQUESTS` | Agent HTTP 限流桶（`/api/v1/agent/`，默认 `2000` /60s，`<= 0` 关闭；#2324） |
| `STP_COUNTER_RECONCILE_INTERVAL_SECONDS` | O(1) 计数器对账 sweep 周期（默认 300） |
| `STP_LOG_LEVEL` | `backend.**` 应用日志级别（默认 `INFO`）；uvicorn 访问/错误日志不受此键影响 |
| `STP_ACCESS_LOG_FULL` | `1`=access log 逐条全记（排查「请求到底到没到」用）；默认关闭=只丢 7 条 agent 内部轮询路径的 **2xx**，非 2xx 恒保留（#3020）。聚合视图见 `stability_api_requests_total` |
| `STP_SIGNAL_LINK_RECONCILE_INTERVAL_SECONDS` | `job_log_signal` ↔ `device_log_event` 补链 sweep 周期（默认 300）；只读路由不补链 |
| `STP_SIGNAL_LINK_RECONCILE_BATCH` | 每个 tick 最多处理的 job 数（默认 200）；积压按 tick 逐步排干 |
| `STP_PLAN_ADMISSION_QUEUE_ENABLED` | `1`=V2 准入队列；默认 `1`。设为 `0` 会停用新派发（不会恢复已移除的 legacy inline dispatch）；存量 QUEUED 仍 drain。灰度见 [`../operations/adr-0026-admission-and-scale-gray-rollout.md`](../operations/adr-0026-admission-and-scale-gray-rollout.md)；`/health` 暴露 `admission_queue_*` |
| `STP_SCRIPT_ROOT` | 脚本扫描根；**必须显式设置**（未设 scan 返回 503，不再回落到 `STP_NFS_ROOT/scripts`）。开发：`<repo>/backend/agent/scripts` |
| `STP_SCRIPT_RUNTIME_ROOT` | 扫描机 ≠ 运行机时 Agent 侧脚本根 |
| `STP_NFS_ROOT` | **脚本专用别名**（#289 钉死）：仅 `backend/agent/scripts/` 下已发布脚本读此名，hot-update 与 PipelineEngine 将其镜像为控制面根的值；控制面根未设置时回落到 `STP_AEE_NFS_ROOT`（B8 G0-a）。控制面本机值**不下发** |
| `STP_AEE_NFS_ROOT` | **日志根**：`devices/`、`dedup/`、`jira/`、`_meta/`，以及 G6 登记的 `evidence/`。控制面与 Agent 指向同一分享 |
| `STP_CONTROL_PLANE_STORAGE_ROOT` | **控制面根（可选，控制面 + Agent）**：分发内容、`mtbf/` 与 `jobs/`；空或未设置时回落到 `STP_AEE_NFS_ROOT`。hot-update 按 fleet 同值下发，并验证路径存在 |
| `STP_LEGACY_LOG_STORAGE_ROOT` | **只读旧日志根（可选，仅控制面下载使用）**：下载路径校验兼容旧 run；空或未设置时不增加候选，下载仍使用当前日志根。写入、上传目标与 retention 不使用此键 |
| ~~`STP_AEE_CIFS_ROOT` / `STP_WATCHER_NFS_BASE_DIR`~~ | 已删除（#289）：唯一主键是 `STP_AEE_NFS_ROOT`，未设即视为未配置（调用方按契约报错/503） |
| `STP_FILE_SERVER_ADDRESS` | 共享存储健康页**左栏控制面**展示 IP（现 15.200）。**不是** CIFS 根 / UNC |
| `STP_AEE_SHARE_ADDRESS` | 健康页**右栏中心存储机**展示 IP。未设 = 与控制面同源（过渡期同机）；分源后必设（#205；现网 15.4） |
| `STP_CONTROL_PLANE_NODE_JOB` | 左栏控制面 node exporter 的 Prometheus job（默认 `file-server`；旧名 `STP_FILE_SERVER_NODE_JOB` 已删除，#289） |
| `STP_STORAGE_NODE_JOB` | 右栏中心存储机 node exporter 的 Prometheus job。同源未设时复用控制面 job；分源后：已配则刮该 job，未配则降级为「外部共享存储未接入采集器」（不误报 `STORAGE_METRICS_UNAVAILABLE`） |
| `STP_SHARED_LOG_CAPACITY_WARNING_AVAIL_GIB` | 共享日志根容量 **warning** 绝对可用阈值（GiB）。未设且盘 `<2 TiB` 时回退 `used_pct≥80`；盘 `≥2 TiB` 时自动 800（对齐 G0-c / #3860） |
| `STP_SHARED_LOG_CAPACITY_CRITICAL_AVAIL_GIB` | 共享日志根容量 **critical** 绝对可用阈值（GiB）。未设且盘 `<2 TiB` 时回退 `used_pct≥90`；盘 `≥2 TiB` 时自动 300（对齐 G0-c / #3860） |
| `STP_AEE_LOCAL_ROOT` | Agent **本机** L1 AEE 根（按机配置；hot-update **不下发**，见 #235） |
| `STP_AGENT_INSTALL_API_URL` | **仅控制面**：`POST /hosts/{id}/install` 注入到 Agent `.env` 的 `API_URL`（站点公开入口 origin，不带路径/凭据）。未配置或非法 → 该接口返回 **400** `AGENT_INSTALL_NOT_CONFIGURED`（不再启动 ansible）；站点安装由 S2 按 `control_plane.public_url` 渲染 |
| `STP_AEE_MAX_CONCURRENT_PULLS` | Agent only。主机级 AEE/`adb pull`+mobilelog/bugreport 并发槽（**默认 2**，#740）。机械盘宿主机保持小值；SSD 可酌情上调。hot-update **不下发**（按机 I/O 能力） |
| `STP_EVENT_UPLOADER_PRUNE_LOCAL` | Agent only。上送成功后删本机事件目录并标 `PRUNED`（**默认 0**）。**禁止** fleet 同步（#217）：hot-update 仅下发 `_FLEET_ENV_KEYS` allowlist（`hot_update_env_overrides()`），本键不在列表中，控制面误设也不会进 payload。风险：CIFS 事后不可读时本地已无副本。灰度：单机改 Agent `.env` + `reload_config` |
| `STP_BACKEND_DEDUP_SCAN_PYTHON` / `_SCRIPT` | **仅控制面**：后端 merge/scan 工具路径（#518 起不再回落旧无前缀键） |
| ~~`STP_DEDUP_SCAN_PYTHON` / `STP_DEDUP_SCAN_SCRIPT`~~ | 已移除（#3075 收口）：原 Agent 侧 scan 工具路径；改由 `STP_DEDUP_SCAN_PACKAGE_REF` 唯一配置 |
| ~~`STP_AGENT_DEDUP_SCAN_PYTHON` / `STP_AGENT_DEDUP_SCAN_SCRIPT`~~ | 已移除（#3075 收口）：原 Agent 路径源键；改由 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` |
| `STP_DEDUP_SCAN_PACKAGE_REF` | **仅 Agent**：包引用 `"<name>/<version>"`（ADR-0033 Phase B，#3075）。空＝未配置（ScanRunner 保持未配置）；设置且拉取核验成功 → scan 工具 python/script 切到 `tools_cache/{name}/{version}/`，任何失败保持未配置（env 路径回退已随 #3075 收口移除）。不进 `AGENT_PATH_ENV_KEYS`（是引用非路径） |
| `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` | **仅控制面**：上述包引用的源键，hot-update 写成无前缀键（空值不推） |
| `STP_SCRIPT_PACKAGES` | **仅 Agent（过渡末期）**：`script:<name>` 步骤按包身份执行（ADR-0051 D4）。**缺省/空 = `strict`**（2026-09-24 审查修复：tree 回退目标已随 Phase 3 删除，默认走已死路径不可接受）；`off`/`on` 仅为兼容告警别名（等同 strict，解析分支待随 fleet env 模板清理删除）；包不可用 = 步骤 exit 2 显式失败。`verify_scripts` 带 `package_sha256` 即整包核验并预热 |
| `STP_AGENT_SCRIPT_PACKAGES` | **仅控制面**：上述开关的源键，hot-update 写成无前缀键（空值不推）。切 `on` 前先 `python tools/dev/check_script_packages.py --publish --packages-root <控制面根>/packages` |
| `STP_PACKAGES_ROOT` | **可选（Agent + 控制面）**：站点包源覆盖；缺省派生自 `{控制面根}/packages`，控制面根未设置时回落到 `{STP_AEE_NFS_ROOT}/packages`（#3075 C4：每站中心存储，与过渡 `tools/` 物理分开）。ADR-0051 Phase 3 起控制面 `POST /scripts/scan` 也从这里读包注册 `script` 行 |
| `STP_TOOL_MANIFEST` | **可选（控制面）**：Git 唯一事实源 `tool_manifest.json` 路径覆盖（测试 / 非仓根部署树）；缺省仓根或 bundle 根。scan、零引用巡检、模板 pin 测试的「版本 head」都从它读 |
| `STP_FLASH_TOOL_DIR` | **引擎按步注入（Agent 步骤子进程）**：SP Flash Tool **V5** 包根。flash 族在用版本（flash_firmware 1.3.18 / flash_preflight 1.0.6；1.3.19 / 1.0.7 起两代并存）在包内 `requires_tools` 声明 `flashtool@1.2444.00.100`，引擎经 `tools_cache` 核验后注入本步 env（fail-closed，不回退主机值；ADR-0051 v1.7 D7）。**hot-update 渲染已撤**（2026-09-26，D7 第 4 片，台账 `flash-tool-dir-env-injection` 结项）；存量主机 `.env` 旧行惰性（被步骤注入覆盖，读主机值的旧版本已 retired）。运维不配置 |
| `STP_FLASH_TOOL_V6_DIR` | **引擎按步注入（Agent 步骤子进程）**：SP Flash Tool **V6** 包根（入口 `SPFlashToolV6`）。`flash_firmware@1.3.19` / `flash_preflight@1.0.7` 声明 `flashtool_v6@1.2444.00.100` 后由引擎整包核验注入，语义与 `STP_FLASH_TOOL_DIR` 同（fail-closed，不回退主机值；ADR-0051 v1.7 D7）。535 / MLD_NX2 等 V6 代际机型用这一代工具；V5 机型不读这个键。**包未发布时声明它的脚本版本整步 exit 2**——发布顺序见 [刷机 Runbook §7](../operations/honor-flash-runbook.md)。运维不配置 |
| `STP_TOOLS_CACHE_ROOT` | **可选（Agent）**：本机解包缓存根覆盖；缺省派生自 `{AGENT_INSTALL_DIR}/tools_cache` |
| `STP_JIRA_BASE_URL` / `STP_JIRA_TOKEN` | **可选**：JIRA REST 基址与 Bearer token（#710）。配置后 dedup 提单前对 `jira_project_key` 做一次存在性探测（`GET /rest/api/2/project/{key}`），404 记 WARNING 不阻断；未配置则跳过探测（保持 best-effort） |
| `STP_UNISOC_LOG_SCAN_PACKAGE_REF` | **仅 Agent**：展锐采集工具（`Monkey-Log-Scan-GT-SPRD`）包引用 `"<name>/<version>"`（ADR-0051 Phase 4a/4b），唯一配置通道；由控制面 `STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF` 经 hot-update 写入，包未配置或核验失败即静默 no-op |
| `STP_UNISOC_SCAN_RESULT_PACKAGE_REF` | **仅 Agent**：展锐汇总去重工具（`Scan-Result-GT`）包引用 `"<name>/<version>"`（ADR-0051 Phase 4a/4b），同上唯一配置通道 |
| `STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF` | **仅控制面**：展锐采集工具包引用的源键，hot-update 写成 `STP_UNISOC_LOG_SCAN_PACKAGE_REF`（空值不推） |
| `STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF` | **仅控制面**：展锐汇总去重工具包引用的源键，hot-update 写成 `STP_UNISOC_SCAN_RESULT_PACKAGE_REF`（空值不推） |
| `STP_UNISOC_LOG_SCAN_POLL_SECONDS` | **仅 Agent**：展锐采集轮询间隔秒（默认 `60`）；host 级手工键，**不进** fleet 同步列表 |
| `STP_SCAN_POLL_MAX_WAIT` | 控制面 `scan_task` 主轮询预算秒数（默认 `300`；#732） |
| `STP_SCAN_ROUND_SHADOW_ENABLED` | B8 G2 影子扫描开关，默认 `0`（关闭）；开启后 Agent 每个扫描周期额外扫描一次，报表仅用于影子轮次与覆盖事实，不进入现行上传、merge 或 extract。由 Owner 决定开启时间 |
| `STP_SCAN_ROUND_INTERVAL_SECONDS` | 影子扫描周期，默认 `21600` 秒（6 小时），必须大于 0；独立于 `Plan.auto_archive_interval_seconds` |
| `STP_SCAN_ROUND_REPORT_WAIT_SECONDS` | 影子轮报表等待期，默认 `7200` 秒（2 小时），必须大于 0 且短于扫描周期；全部期望项覆盖时提前关闭 |
| `STP_SCAN_ROUND_MERGE_MAX_ATTEMPTS` | 影子轮 merge 总尝试上限，默认 `3`，必须大于等于 1；失败后至少等待一个报表等待期，耗尽后进入 `FAILED_FINAL`，仅人工重置可恢复 |
| `STP_DEDUP_FIRST_ENABLED` | B8 阶段二「先去重」入场开关（ADR-0062 D3 第 1 条 / D13 第 5 条），默认 `0`（关闭）。关闭只阻止**之后**的分区进入先去重，已固化 `DEDUP_FIRST` 的分区继续按既有模式处理回执、读取、下载与回收；必须与 `STP_SCAN_ROUND_SHADOW_ENABLED=1` 同开，否则 Settings 校验直接报错。开启时间由 Owner 按 #3800 §5 决定 |
| `STP_DEDUP_FIRST_PLAN_RUN_IDS` | Owner 显式批准的**实际 PlanRun id** 白名单，逗号或空白分隔（例 `1257,1261`），默认空=没有任何 run 获批。作用域不按 Plan 扩展：同一 Plan 的兄弟 run 各自判定。非数字或越界取值在校验时即报错，避免试点 run 被静默漏掉 |
| `STP_DEDUP_FIRST_MTK_ALL_RUNS` | B8 阶段二 MTK 全量放量开关（ADR-0062 §9.2 阶段 B），默认 `0`（关闭）。开启后，所有实际 `plan_run_id >= STP_DEDUP_FIRST_MIN_PLAN_RUN_ID` 的 MTK 分区均进入 `DEDUP_FIRST` 准入候选（仍与白名单取并集，且维持全主机 `scan_round_v1` 能力校验与旧链副作用拦截）；必须同时开启 `STP_DEDUP_FIRST_ENABLED=1` 并设置正整数 `STP_DEDUP_FIRST_MIN_PLAN_RUN_ID`，否则启动校验直接报错 |
| `STP_DEDUP_FIRST_MIN_PLAN_RUN_ID` | MTK 全量放量切量水位下界（默认 `0`），仅当 `STP_DEDUP_FIRST_MTK_ALL_RUNS=1` 时生效且必须为正整数。小于该 ID 的存量/在途无记录分区绝不因全量开关被改写（遵守 ADR-0062 D13 第 2 条）；切量时设为当前生产库最大 `plan_run.id + 1` |
| `STP_DEDUP_FIRST_UNISOC_ENABLED` | B21 阶段 C 展锐（UNISOC）「先去重」入场开关（ADR-0062 v2.2 §9.2 阶段 C），默认 `0`（关闭），与 MTK 开关组正交隔离。必须与 `STP_SCAN_ROUND_SHADOW_ENABLED=1` 同开，否则 Settings 校验报错 |
| `STP_DEDUP_FIRST_UNISOC_PLAN_RUN_IDS` | Owner 显式批准的展锐**实际 PlanRun id** 白名单，逗号或空白分隔，默认空=无 run 获批；作用域不按 Plan 扩展，非法取值在校验期报错 |
| `STP_DEDUP_FIRST_UNISOC_ALL_RUNS` | B21 阶段 C 展锐全量放量开关，默认 `0`（关闭）。开启后，所有实际 `plan_run_id >= STP_DEDUP_FIRST_UNISOC_MIN_PLAN_RUN_ID` 的展锐分区进入 `DEDUP_FIRST` 候选（与白名单取并集，维持 `unisoc_dedup_first_v1` 全主机能力校验与旧链副作用拦截）；必须同配 `STP_DEDUP_FIRST_UNISOC_ENABLED=1` 与正整数水位下界 |
| `STP_DEDUP_FIRST_UNISOC_MIN_PLAN_RUN_ID` | 展锐全量放量切量水位下界（默认 `0`），仅当 `STP_DEDUP_FIRST_UNISOC_ALL_RUNS=1` 时生效且必须为正整数，硬隔离切量前历史/在途展锐分区 |
| `STP_SCAN_POLL_PER_HOST_SECONDS` | 叠加预算：`MAX_WAIT + n_triggered * PER_HOST`（默认 `0`） |
| `STP_SCAN_POLL_INTERVAL` | 轮询间隔秒（默认 `10`） |
| `STP_SCAN_POLL_GRACE_SECONDS` | 高进度宽限秒数（默认 `120`；就绪率≥ratio 且缺口≤max_missing 时一次） |
| `STP_SCAN_POLL_GRACE_RATIO` | 触发宽限的最低就绪率（默认 `0.9`） |
| `STP_SCAN_POLL_GRACE_MAX_MISSING` | 触发宽限的最大缺口 host 数（默认 `3`） |
| `STP_HOST_MAINTENANCE_TTL_SECONDS` | 升级维护窗口兜底 TTL 秒（默认 `900`，上限 `3600`）；持有进程崩溃后窗口按此过期（#960） |
| `STP_SMTP_TIMEOUT_SECONDS` | 通知 SMTP 网络 deadline 秒（默认 `15`；#1122） |
| `STP_NOTIFY_WEBHOOK_TIMEOUT_S` | 通知 Webhook 单通道网络 deadline 秒（默认 `10`；#1167 P4） |
| `STP_NOTIFY_DINGTALK_TIMEOUT_S` | 通知钉钉单通道网络 deadline 秒（默认 `10`；#1167 P4） |
| `STP_NOTIFY_SAQ_RETRIES` | 通知 SAQ 入队重试次数；默认派生自 D5 策略上限（`DEFAULT_RETRY_POLICY.max_attempts`，当前 `3`），非法值告警回落、下限 `1`（#1167 P5） |
| `STP_NOTIFY_SAQ_TIMEOUT_S` | 通知 SAQ 单次 job 上限秒（默认 `120`）；须覆盖「一次投递串行经过全部通道」的最坏耗时（#1167 P5） |
| `BACKGROUND_POOL_SIZE` | 后台线程池 worker 数（默认 `8`；#1122） |
| `BACKGROUND_POOL_MAX_QUEUE` | 后台线程池待提交队列上限（默认 `200`）；满即拒绝，不再无界堆积（#1122） |
| `STP_RUN_CONSOLE_LOG_ROOT` | RunConsole 日志根目录（默认 `logs/console`）。**多实例部署须对全部实例可见**（同机多进程天然共享；多机需挂同一存储），否则跨实例日志 replay 返回 `replay_unavailable`（#1737 P4） |
| `STP_RUN_CONSOLE_REPLAY_MAX_LINES` | RunConsole replay 单次回放行数上限（默认 `2000`；#1124） |
| `STP_RUN_CONSOLE_TERMINAL_RETENTION_SECONDS` | RunConsole 终态运行记录保留秒数（默认 `3600`；#1124） |
| `STP_RUN_CONSOLE_CANCEL_WAIT_SECONDS` | 跨实例 cancel 等待 owner ack 的上界秒数（默认 `3`；超时 fail-closed；#1737 P3） |
| `PLAN_RUN_RETENTION_DAYS` | 已终态 PlanRun 及其明细的保留天数（默认 `3`）。明细随 run 一并删除：job、step_trace、产物登记、日志信号由 `run_retention_cleanup` 显式删除，逐用例结果经外键 `CASCADE` 删除。**生产覆盖为 `36500`**，即实际停用清理、保留全部历史（owner 2026-09-25 确认有意；治理已转出至 #4757，原过渡台账 `plan-run-retention-disabled` 已于 2026-12-31 `dropped`）。**新站点**若沿用默认值，3 天后会删掉全部运行明细——首跑前须显式决定 |
| `COMPAT_RERUNS_RETENTION_DAYS` | `compat_reruns/` 派生族（一次受控兼容补跑的独立产物，#4045）自己的保留天数（默认 `3`）。**不得**继承 `PLAN_RUN_RETENTION_DAYS`：生产把它覆盖为 `36500`，沿用同一旋钮会让 Dry-run 候选恒空，而读数看起来像「没有要回收的产物」（裁决 1 = (a)）。站点若要让补跑产物活过厂商回单周期，**必须**显式放宽本值。`0` 沿用 PlanRun/audit 家族语义：cutoff=now，该层全部到期。本值**不**开启自动回收窗口——回收只能人工逐笔确认（原过渡台账 `compat-reruns-auto-window` 已于 2026-12-31 `dropped`，不再计划为 V1 开自动窗口） |
| `COMPAT_RERUN_PURGE_BATCH_LIMIT` | 一次人工确认最多回收多少笔补跑产物（默认 `20`，下界 `1`）。上限必须为正：把 `0` 解释成「无上限」会把「想少删」变成最危险的动作（同 #2278 对 `PLAN_RUN_RETENTION_BATCH_SIZE` 的判定）。超过上限**整笔拒绝**，不做部分执行 |
| `STP_ADMIN_USER` / `STP_ADMIN_PASSWORD` | Compose 开发初始化管理员；**禁止**用于生产默认值 |

### Agent 协议门禁

| 变量 | 说明 |
|------|------|
| `STP_AGENT_MIN_VERSION` | claim 最低协议版本。**未设置时关闭门控**（旧 Agent 可继续 claim）。舰队升级后再显式设置（如 `2.0.0`），低于门槛返回 **426** `AGENT_UPGRADE_REQUIRED`。 |

滚动建议：先热更新 Agent → 再设置 `STP_AGENT_MIN_VERSION`。见 [`../operations/agent-version-and-hot-update.md`](../operations/agent-version-and-hot-update.md)。

---

B8 G0-a 的脚本子进程兼容：已发布的 MTBF、Sleep、PowerCycle、GPU 脚本还会用
`STP_AEE_NFS_ROOT` 访问分发配置和结果。设置控制面根后，PipelineEngine 仅在脚本子进程
将这个历史键映射到控制面根；Agent 主进程的日志上传、scan、spill 保持使用日志根。
控制面根未设置时，派生 env 逐键不变。G0-a 合入不执行切盘；G0-b 由 Owner 设置两个新键。

下载与读取接受当前根和只读旧根。JobArtifact 登记显式按 `storage_families.py` 的 jobs 族
选择当前控制面根；DLE 回执（含 unassigned 回落）只接受当前日志根。仅配置只读旧根
不能启用写入或登记；旧根与控制面根同路径时，旧日志族仍不得登记为 JobArtifact。

## 2. Job / 租约超时（`backend/core/job_timeout_config.py`）

| 变量 | 生产默认 | 说明 |
|------|---------|------|
| `DISPATCHED_TIMEOUT_SECONDS` | 120 | PENDING 超时 → FAILED；**同 host 仍有 RUNNING 时不杀排队 PENDING** |
| `RUNNING_HEARTBEAT_TIMEOUT_SECONDS` | 900 | RUNNING 心跳丢失 → UNKNOWN |
| `PATROL_RUNNING_HEARTBEAT_TIMEOUT_SECONDS` | 300（dev 180） | patrol 阶段心跳窗口 |
| `HOST_HEARTBEAT_TIMEOUT_SECONDS` | 300 | session_watchdog 判定 host 掉线的窗口；#1518 起单点收敛（此前该处默认 120——窗口实际上扩大了 2.5 倍） |
| `PATROL_STALL_MULTIPLIER` | 3 | patrol stall 倍数 |
| `STEP_TRACE_STALL_SECONDS` | 3600 | 最新 step_trace 终态超过此秒数 → UNKNOWN（0=关闭，#3061） |
| `UNKNOWN_GRACE_SECONDS` | 300 | UNKNOWN grace 后释放租约并 FAILED |
| `ABORT_REAPER_GRACE_SECONDS` | 60 | abort ACK 超时 → UNKNOWN（租约仍保留） |
| `PRECHECK_QUEUE_STALE_SECONDS` | 90 | precheck SAQ 丢失后补 enqueue 窗口 |
| `PRECHECK_ACTIVE_STALE_SECONDS` | 180 | precheck worker 失联判定 |

兼容旧名：`RUN_DISPATCHED_TIMEOUT_SECONDS` / `RUN_HEARTBEAT_TIMEOUT_SECONDS`。

---

## 3. Agent

| 变量 | 说明 |
|------|------|
| `API_URL` | 控制平面地址 |
| `HOST_ID` | 须与 DB `host.id` 对齐（不可为 `0`；推荐 `198.51.100.6` → `198-51-100-6`） |
| `STP_AGENT_REPORT_IP` | Python Agent 可选的单机 IPv4。启动时读取，自动注册、版本检查和周期心跳共用此 `host.ip`。修改后需重启 Agent。 |
| `AGENT_SECRET` | 与控制平面一致 |
| `POLL_INTERVAL` | claim 轮询间隔（秒） |
| `ADB_PATH` / `ANDROID_ADB_SERVER_PORT` | WSL 联调端口须 `5039` |
| `STP_AEE_LOCAL_ROOT` | HDD AEE（默认 `/mnt/hdd/aee_events`） |
| `STP_WATCHER_ENABLED` | Watcher 子系统开关（默认 `true`） |
| `STP_WATCHER_AEE_WAKE_MIN_INTERVAL_SECONDS` | AEE `db_history` 实时唤醒最小间隔地板（秒，默认 `2.0`；自上一拍结束起算，防短时多次写入触发无界忙等；非正数或非法值回退默认；#4513） |
| `STP_DEVICE_LOG_EVENT_ENABLED` | ADR-0028 DLE + EventUploader **单一开关**（#287 合并双 flag），未设时代码默认开，`=0` 显式关闭；控制面非空值经 hot-update fleet 同步（#218）。过滤模型是唯一路径（`STP_EVENT_UPLOADER_*` 双键已删除） |
| `STP_EVENT_UPLOADER_PRUNE_LOCAL` | 上送成功后删本机目录→`PRUNED`（**默认 0**）。**勿**进 fleet（#217）；单机 `.env` + `reload_config` |
| `STP_LOCAL_DISK_SPILL_THRESHOLD` / `_TARGET` | HddSpill 触发/回落水位（%）；**百分比一律按可写占比 `used/(used+avail)`（等价 `df` 的 `Use%`）比较，不按 `usage_percent`**——后者不含文件系统保留块，在默认 5% 保留的 ext4 上天花板约 94.91%，导致 `STP_HDD_SPILL_CRITICAL_PCT=98.0` 这类阈值在盘写满时也永不可达（#4057）；改阈值须**重启** Agent（configure 后不可热改） |
| `STP_FIRMWARE_CACHE_DIR` / `_FALLBACK_DIR` | Agent L1 固件本地缓存一级/二级根（ADR-0064）；缺省分别为 `{AGENT_INSTALL_DIR}/firmware_cache` 与 `STP_AEE_LOCAL_ROOT` 同级 `stp_firmware_cache`；同 `st_dev` 自动跳过二级；拒绝 nfs/cifs/tmpfs |
| `STP_FIRMWARE_CACHE_RESERVE_GB` / `_MAX_GB` / `_MAX_PCT` | 固件缓存硬空间守卫（默认 20 / 60 / 30）；与 AEE 同盘时写后 `writable_percent ≤ spill_threshold - 10%` |
| `STP_FIRMWARE_CACHE_TTL_DAYS` / `_CLEANUP_INTERVAL_SECONDS` | 后台 TTL 清理（默认 14 天 / 6h） |
| `STP_FIRMWARE_TRANSFER_PERMIT_WAIT_TIMEOUT_SECONDS` / `_UNREACHABLE_TIMEOUT_SECONDS` | 控制面传输许可等待/不可达上限（默认 3600 / 300）；`reload_config` 经 Settings 缓存清除后生效 |
| `STP_STEP_LOG_STREAM` | `1`=pipeline 日志经 SocketIO 批推送；`0`=保持 no-op（ADR-0026 P2-2） |
| `STP_LOG_BATCH_MAX_LINES` / `STP_LOG_BATCH_FLUSH_MS` | step_log 批大小与定时 flush（默认 50 / 200） |
| `STP_AEE_NFS_ROOT` | **日志根**：upload / spill / merge 使用此键 |
| `STP_CONTROL_PLANE_STORAGE_ROOT` | **控制面根（可选）**：与控制面同值；未设置时回落到 `STP_AEE_NFS_ROOT` |
| `STP_LEGACY_LOG_STORAGE_ROOT` | 仅控制面下载校验读取，不下发 Agent；不参与写入或清理 |

在无默认路由的 Compose 网络中，为每个容器分配唯一的固定 IPv4 和独立的 `HOST_ID`。
例如，容器地址为 `198.51.100.6` 时，可设置 `HOST_ID=198-51-100-6` 和
`STP_AGENT_REPORT_IP=198.51.100.6`。启动前由环境维护者核对地址与容器一致且没有重复。

- 未设置 `STP_AGENT_REPORT_IP` 时沿用自动探测，探测失败仍回退到 `127.0.0.1`。要恢复自动探测，请移除该变量。
- 显式设置时跳过选路探测。空值、格式错误、回环地址（`127.0.0.0/8`）、`0.0.0.0` 和组播地址都会让 Agent 在注册或发送心跳前以退出码 `2` 终止。
- 进程环境优先于 Agent 自行加载的 `.env`。此项仅影响上报地址，保留 `HOST_ID` 与自动注册规则，不改变网卡、监听地址或 ADB 连接。`HOST_IP` 仍仅供测试脚本使用。

热更新会附带控制面 `pipeline_schema.json` 与 Agent `VERSION`（code revision）。  
热更新还会**行级合并**舰队级 `.env` 键（安装布局路径 + 控制面 `backend/.env` 中非空的 `STP_*` 等）；`HOST_ID`、`STP_AGENT_REPORT_IP`、`API_URL`、`ANDROID_ADB_SERVER_PORT` 等 per-host 键不同步。见 [`../operations/agent-version-and-hot-update.md`](../operations/agent-version-and-hot-update.md)。

---

## 4. 测试

见 [`.env.test.example`](../../.env.test.example) 与 [`testing.md`](./testing.md)。

| 变量 | 说明 |
|------|------|
| `TESTING=1` | conftest 自动设置；跳过 Redis/SAQ/Scheduler lifespan |
| `TEST_DATABASE_URL` | **仅**隔离测试库；生产机禁止指向业务库 |
| `JWT_SECRET_KEY` | 测试必备（例见 `.env.test.example`） |

---

## 5. 相关文档

- 方案 C 存储：[../design/2026-plan-c-storage-and-access.md](../design/2026-plan-c-storage-and-access.md)
- 存储角色与别称：[../design/2026-storage-roles-and-aliases.md](../design/2026-storage-roles-and-aliases.md)
- 执行协议：[../design/07-execution-protocol.md](../design/07-execution-protocol.md)
- 生产清单：[../production-minimum-deployment-checklist.md](../production-minimum-deployment-checklist.md)

---

## 6. 已移除的键

> **本节是「配置键已不存在读取点」的唯一登记面**（#2661 补：此前删除只留在 commit 里，
> 读者既查不到某个键什么时候没的，也无从判断「文档里还写着它」是正当引用还是陈旧失真）。
> 机器判据由 `tests/test_removed_env_keys.py` 承担：解析下表第一列的 code span 得到键名，
> 再扫全仓（`docs/**` 除 `docs/archive/**`、`docs/notes/**`；`backend/**`；
> `deploy/**`；`tools/**`；`scripts/**`；`.github/workflows/*.yml`——文件集合取
> `git ls-files`，且**只取后缀 ∈ {`.md`,`.py`,`.yml`,`.yaml`,`.sh`,`.example`} 或名字含
> `.env` 的文件**：`.service` / `.conf` / `.sql` 等**不在扫描面内**，往这些文件里写已删键
> 守卫不会响（#2999 记为已知面，扩展后缀前先确认没有存量命中）），要求每一处命中
> **同一行内**带 `已移除` / `已删除` / `无读取点` / `removed` 之一——裸引用即红。
> `docs/archive/**`（openspec 留档）与 `docs/notes/**`（一次性 Note，追加式历史）按「历史
> 陈述不追改」的既有实践排除，与 ADR 正文里 `~~划线 + 已移除`` 的勘误形态同源。
>
> 新增一行即可让「删掉的键」继续被机器看着；**删掉 `MIN_LEDGER_KEYS` 里的键则守卫红**——
> 该清单是手工维护的**独立下界**，不从本表派生（派生会让「删掉整张表」重新成为绕过手段），
> 代价是两处维护：§6 每新增一行须同步把键加进 `tests/test_removed_env_keys.py` 的
> `MIN_LEDGER_KEYS`，否则删掉该行**不会**红（〔#3099〕：此前这句写作「删掉一行则守卫红
> （表内键是判据的下界）」，对非下界行不成立）。
>
> **本表同时是 hot-update 主机侧删键的登记源（#3356 候选 2）**：`backend/services/agent_env_sync.py`
> 的 `RETIRED_ENV_KEYS` 经测试与本表**逐键相等**（双向红：这里加行/删行而运行时表不同步 ⇒ 红），
> 每次热更新经特权 wrapper `sync-env --retired-keys-b64` 从主机 `.env` 删除这些行，实际删到的键
> 回传哨兵 `STP_ENV_RETIRED_REMOVED`（API 响应 `env_keys_retired`，可审计）。退役一个**渲染键**的
> 顺序：先从渲染面移除（`_install_dir_env_overrides` / fleet / agent-scoped 各表），再在本表加行并
> 同步 `RETIRED_ENV_KEYS`——两步颠倒会被「退役键 ∩ 渲染面 = ∅」判据拦下（wrapper 收到相交集载荷
> 直接 fail-closed，渲染面被静默删空）。

| 键 | 状态 | 真实读取点 | 现状 / 落点 |
|---|---|---|---|
| `USE_SESSION_WATCHDOG` | 已移除（#737，`5dc2d030`；三份后端 `.env*.example` 同步清除） | 无 | `session_watchdog_once()` 由 APScheduler 常驻调度，**无开关**；互斥对象 legacy `heartbeat_monitor` 已不在 `backend/tasks/`。旧叙述保留在 ADR-0002/0003/0004 并加行内标注 |
| `BACKPRESSURE_LAG_THRESHOLD` | 已移除（Redis 背压于 Phase 4 移除；#737 `5dc2d030` 清示例） | 无 | 无替代旋钮：`backend/services/agent_host_heartbeat.py::get_backpressure()` 恒返回 `None`（SocketIO 自带 TCP 背压） |
| `BACKPRESSURE_RELEASE_THRESHOLD` | 已移除（同 `BACKPRESSURE_LAG_THRESHOLD`） | 无 | 同上——迟滞释放对（lag/release）随 Redis 背压一起消失，不再存在「恢复阈值」 |
| `BACKPRESSURE_LOG_RATE_LIMIT` | 已移除（同上） | 无 | 日志速率上限不再取静态 env：`suggested_log_rate_limit()` 按在线 host 数派生，真实旋钮是 `STP_LOG_RATE_LIMIT_BASE` / `STP_LOG_RATE_LIMIT_MIN` |
| `ENABLE_CRON_SCHEDULER` | 已移除（**全仓零读取点**，#2999 登记；此前只留在 ADR-0002 正文与 `docs/archive/**` 里，既无账也无门禁） | 无 | cron 派发常驻无开关：`backend/scheduler/app_scheduler.py::register_schedules` 无条件 `_add(..., id="cron_check")`，真实旋钮是 `CRON_POLL_INTERVAL`；`backend/scheduler/cron_scheduler.py::check_and_fire_schedules` 由该 interval 驱动。ADR-0002 正文已按 `USE_SESSION_WATCHDOG` 的同形写法加行内标注 |
| `STP_UNISOC_LOG_SCAN_PYTHON` | 已移除（ADR-0051 Phase 4b，ADR-0042 D3 v1.3 豁免；`.env*.example` 同步清除） | 无 | `UnisocScanRunner.configure` 统一经 `STP_UNISOC_LOG_SCAN_PACKAGE_REF` + `tools_cache` 解析包内入口（`python=null` 使用 Agent 自身解释器），不再读 env 路径回退 |
| `STP_UNISOC_LOG_SCAN_SCRIPT` | 已移除（同 `STP_UNISOC_LOG_SCAN_PYTHON`） | 无 | 同上——脚本路径由 `Monkey-Log-Scan-GT-SPRD` 包 manifest 给出 |
| `STP_UNISOC_SCAN_RESULT_PYTHON` | 已移除（同 `STP_UNISOC_LOG_SCAN_PYTHON`） | 无 | `UnisocScanRunner.configure` 统一经 `STP_UNISOC_SCAN_RESULT_PACKAGE_REF` + `tools_cache` 解析包内入口（`python=null` 使用 Agent 自身解释器） |
| `STP_UNISOC_SCAN_RESULT_SCRIPT` | 已移除（同 `STP_UNISOC_LOG_SCAN_PYTHON`） | 无 | 同上——脚本路径由 `Scan-Result-GT` 包 manifest 给出 |
| `STP_AGENT_UNISOC_LOG_SCAN_PYTHON` | 已移除（ADR-0051 Phase 4b；`agent_env_sync` 与 `backend/.env.example` 同步清除） | 无 | 源键改用 `STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF` |
| `STP_AGENT_UNISOC_LOG_SCAN_SCRIPT` | 已移除（同 `STP_AGENT_UNISOC_LOG_SCAN_PYTHON`） | 无 | 源键改用 `STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF` |
| `STP_AGENT_UNISOC_SCAN_RESULT_PYTHON` | 已移除（同 `STP_AGENT_UNISOC_LOG_SCAN_PYTHON`） | 无 | 源键改用 `STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF` |
| `STP_AGENT_UNISOC_SCAN_RESULT_SCRIPT` | 已移除（同 `STP_AGENT_UNISOC_LOG_SCAN_PYTHON`） | 无 | 源键改用 `STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF` |
| `STP_DEDUP_SCAN_PYTHON` | 已移除（#3075 收口；`.env*.example` 同步清除） | 无 | `ScanRunner.configure` 统一经 `STP_DEDUP_SCAN_PACKAGE_REF` + `tools_cache` 解析包内入口，不再读 env 路径回退 |
| `STP_DEDUP_SCAN_SCRIPT` | 已移除（同 `STP_DEDUP_SCAN_PYTHON`） | 无 | 同上——脚本路径由 `Start-Log-Scan` 包 manifest 给出；`EvidenceUploader._resolve_aee_extract_tool` 同包根定位 |
| `STP_AGENT_DEDUP_SCAN_PYTHON` | 已移除（#3075 收口；`agent_env_sync` 与 `.env*.example` 同步清除） | 无 | 源键改用 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` |
| `STP_AGENT_DEDUP_SCAN_SCRIPT` | 已移除（同 `STP_AGENT_DEDUP_SCAN_PYTHON`） | 无 | 源键改用 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` |

---

## 附录：运行时读取清单（自动生成，勿手改）

> 生成：`python tools/dev/env_inventory.py --write`；  
> 校验：`python tools/dev/env_inventory.py --check`（已接入 `run_gates.py` 的
> `check:quick` / `check:pr`）：只比较**语义**（名称/默认值/登记状态/类别），
> 纯行号平移不触发；`读取点` 列是上次 `--write` 的导航快照，可能与当前行号有偏差（#2999：该列刻意不参与比对，故 main 上曾长期是过期行号而门禁恒绿——要新鲜度就重跑
> `--write`，别把它当被守护的事实）。
> 覆盖范围：`backend/**/*.py`（不含 `backend/agent/scripts/**`——版本化脚本目录
> 自管环境契约，见 ADR-0020）+ ADR-0042 的 Settings 类字段（`validation_alias`/
> `alias`/`AliasChoices`/`env_prefix`）；`示例` 列 ✅ = 该名出现在任一 `.env*.example`
> （含注释态条目），`—` = 仅内部/开发使用、未进运维模板。

<!-- env-inventory:begin（generated：python tools/dev/env_inventory.py --write） -->

共 **373** 个读取名（`backend/**`，不含 `backend/agent/scripts/**`；含 ADR-0042 Settings 字段）：**325** 个已在 `.env*.example` 登记，**48** 个声明为内部（理由见下节）。
示例文件是**运维模板**（承载需要运维/机型调整的子集）；本表是**代码侧完整清单**。
门禁：每个读取名必须「登记进示例」或「内部声明」二选一，二者之外即红。

| 变量 | 默认 | 示例 | 类别 | 首个读取点（导航快照，不比行号） |
|---|---|---|---|---|
| `ABORT_REAPER_GRACE_SECONDS` | `60` | ✅ | 运行时 | `backend/core/job_timeout_config.py:93` |
| `ADB_PATH` | `adb` | ✅ | 运行时 | `backend/agent/pipeline_engine.py:1180` |
| `ADMISSION_REQUEUE_BACKOFF_SECONDS` | `60` | ✅ | 运行时 | `backend/core/settings/scheduler.py:136` |
| `AGENT_INSTALL_DIR` | `-` | ✅ | 运行时 | `backend/agent/config.py:21` |
| `AGENT_LEASE_EXTEND_BATCH_CHUNK` | `100` | ✅ | 运行时 | `backend/agent/settings.py:172` |
| `AGENT_LEASE_EXTEND_BATCH_MAX` | `200` | ✅ | 运行时 | `backend/services/agent_lease_extend.py:39` |
| `AGENT_LEASE_TTL` | `600` | ✅ | 运行时 | `backend/agent/settings.py:174` |
| `AGENT_LOCK_RENEWAL_INTERVAL` | `60` | ✅ | 运行时 | `backend/agent/settings.py:170` |
| `AGENT_POST_RETRIES` | `3` | ✅ | 运行时 | `backend/agent/api_client.py:43` |
| `AGENT_POST_RETRY_BASE_DELAY` | `1` | ✅ | 运行时 | `backend/agent/api_client.py:47` |
| `AGENT_SECRET` | `` | ✅ | 运行时 | `backend/agent/aee/scan_scope.py:241` |
| `AGENT_TERMINAL_ABORT_JITTER_SECONDS` | `5` | ✅ | 运行时 | `backend/agent/api_client.py:71` |
| `AGENT_TERMINAL_UPLOAD_CONCURRENCY` | `2` | ✅ | 运行时 | `backend/agent/api_client.py:65` |
| `AIMONKEY_RESOURCE_DIR` | `` | ✅ | 运行时 | `backend/agent/aimonkey_paths.py:23` |
| `API_URL` | `http://127.0.0.1:8000` | ✅ | 运行时 | `backend/agent/aee/scan_scope.py:241` |
| `ARTIFACT_RETENTION_DAYS` | `30` | ✅ | 运行时 | `backend/core/settings/scheduler.py:118` |
| `AUDIT_LOG_BUSINESS_RETENTION_DAYS` | `90` | ✅ | 运行时 | `backend/core/settings/scheduler.py:178` |
| `AUDIT_LOG_RETENTION_BATCH_SIZE` | `5000` | ✅ | 运行时 | `backend/core/settings/scheduler.py:181` |
| `AUDIT_LOG_RETENTION_INTERVAL_SECONDS` | `3600` | ✅ | 运行时 | `backend/core/settings/scheduler.py:183` |
| `AUDIT_LOG_SECURITY_RETENTION_DAYS` | `180` | ✅ | 运行时 | `backend/core/settings/scheduler.py:179` |
| `AUDIT_LOG_SESSION_RETENTION_DAYS` | `30` | ✅ | 运行时 | `backend/core/settings/scheduler.py:177` |
| `AUTH_ACCESS_COOKIE_NAME` | `stp_access_token` | ✅ | 运行时 | `backend/core/settings/security.py:44` |
| `AUTH_COOKIE_PATH` | `/` | ✅ | 运行时 | `backend/core/settings/security.py:46` |
| `AUTH_COOKIE_SAMESITE` | `lax` | ✅ | 运行时 | `backend/core/settings/security.py:48` |
| `AUTH_COOKIE_SECURE` | `0` | ✅ | 运行时 | `backend/core/settings/security.py:47` |
| `AUTH_REFRESH_COOKIE_NAME` | `stp_refresh_token` | ✅ | 运行时 | `backend/core/settings/security.py:45` |
| `AUTO_ARCHIVE_POLL_INTERVAL_SECONDS` | `120` | ✅ | 运行时 | `backend/core/settings/scheduler.py:73` |
| `AUTO_REGISTER_HOST` | `false` | ✅ | 运行时 | `backend/agent/settings.py:296` |
| `AUTO_REGISTER_MAX_RETRIES` | `0` | ✅ | 运行时 | `backend/agent/settings.py:297` |
| `AUTO_REGISTER_RETRY_DELAY` | `10` | ✅ | 运行时 | `backend/agent/settings.py:298` |
| `BACKGROUND_POOL_MAX_QUEUE` | `200` | ✅ | 运行时 | `backend/core/thread_pool.py:22` |
| `BACKGROUND_POOL_SIZE` | `8` | ✅ | 运行时 | `backend/core/thread_pool.py:20` |
| `CHAIN_RECONCILER_INTERVAL_SECONDS` | `60` | ✅ | 运行时 | `backend/core/settings/scheduler.py:60` |
| `CHAIN_RECONCILE_BATCH_SIZE` | `100` | ✅ | 运行时 | `backend/core/settings/scheduler.py:133` |
| `CHAIN_TRIGGER_SETTLE_READY_GATE_ENABLED` | `True` | ✅ | 运行时 | `backend/core/settings/scheduler.py:70` |
| `CHAIN_TRIGGER_SETTLE_SECONDS` | `180` | ✅ | 运行时 | `backend/core/settings/scheduler.py:65` |
| `COMPAT_RERUNS_RETENTION_DAYS` | `3` | ✅ | 运行时 | `backend/core/settings/scheduler.py:160` |
| `COMPAT_RERUN_PURGE_BATCH_LIMIT` | `20` | ✅ | 运行时 | `backend/core/settings/scheduler.py:163` |
| `COMPAT_RERUN_SUPPLY_MAX_BATCH_BYTES` | `-` | ✅ | 运行时 | `backend/core/settings/scheduler.py:167` |
| `COMPAT_RERUN_SUPPLY_MAX_EVENTS` | `200` | ✅ | 运行时 | `backend/core/settings/scheduler.py:166` |
| `COMPAT_RERUN_SUPPLY_MAX_EVENT_BYTES` | `-` | ✅ | 运行时 | `backend/core/settings/scheduler.py:168` |
| `COMPAT_RERUN_SUPPLY_TIMEOUT_SECONDS` | `-` | ✅ | 运行时 | `backend/core/settings/scheduler.py:169` |
| `COORDINATOR_HEARTBEAT_INTERVAL` | `30` | ✅ | 运行时 | `backend/agent/settings.py:205` |
| `COORDINATOR_HEARTBEAT_TIMEOUT_SECONDS` | `300` | ✅ | 运行时 | `backend/core/settings/scheduler.py:122` |
| `COORDINATOR_MAX_PLAN_RUN_HOSTS` | `200` | ✅ | 运行时 | `backend/agent/settings.py:206` |
| `CORS_ALLOW_HEADERS` | `-` | ✅ | 运行时 | `backend/core/settings/security.py:57` |
| `CORS_ALLOW_METHODS` | `-` | ✅ | 运行时 | `backend/core/settings/security.py:56` |
| `CORS_ORIGINS` | `-` | ✅ | 运行时 | `backend/core/settings/security.py:55` |
| `CRON_POLL_INTERVAL` | `30` | ✅ | 运行时 | `backend/core/settings/scheduler.py:56` |
| `DATABASE_URL` | `` | ✅ | 运行时 | `backend/agent/tests/test_env_isolation.py:34` |
| `DEVICE_LOCK_LEASE_SECONDS` | `600` | ✅ | 运行时 | `backend/services/agent_job_heartbeat.py:27` |
| `DEVICE_OFFLINE_TIMEOUT` | `60` | ✅ | 运行时 | `backend/api/routes/heartbeat.py:158` |
| `DEVICE_SNAPSHOT_INTERVAL` | `30` | ✅ | 运行时 | `backend/api/routes/heartbeat.py:57` |
| `DISPATCHED_TIMEOUT_SECONDS` | `120` | ✅ | 运行时 | `backend/core/job_timeout_config.py:51` |
| `DISPATCH_SYNC_MAX_ATTEMPTS` | `1` | ✅ | 运行时 | `backend/services/precheck/__init__.py:18` |
| `ENV` | `` | ✅ | 运行时 | `backend/core/job_timeout_config.py:31` |
| `FAKE_TAR_SLEEP` | `0.15` | — | 测试 | `backend/agent/tests/test_script_progress_stamps.py:81` |
| `FINISHTEST_ENTRY` | `-` | — | 测试 | `backend/agent/tests/test_finish_sigterm_tmp_cleanup_2980.py:43` |
| `FINISHTEST_MARKER` | `-` | — | 测试 | `backend/agent/tests/test_finish_sigterm_tmp_cleanup_2980.py:44` |
| `FINISHTEST_TMP` | `-` | — | 测试 | `backend/agent/tests/test_finish_sigterm_tmp_cleanup_2980.py:75` |
| `FLASH_LANE_HANDOFF_GRACE_SECONDS` | `180` | — | 运行时 | `backend/core/settings/scheduler.py:127` |
| `HOST_HEALTH_PROBE_CONCURRENCY` | `4` | ✅ | 运行时 | `backend/core/settings/scheduler.py:112` |
| `HOST_HEALTH_PROBE_INTERVAL_SECONDS` | `600` | ✅ | 运行时 | `backend/core/settings/scheduler.py:111` |
| `HOST_HEALTH_PROBE_STRIKE_NEED` | `2` | ✅ | 运行时 | `backend/core/settings/scheduler.py:114` |
| `HOST_HEALTH_PROBE_TIMEOUT_SECONDS` | `10` | ✅ | 运行时 | `backend/core/settings/scheduler.py:113` |
| `HOST_HEARTBEAT_TIMEOUT_SECONDS` | `300` | ✅ | 运行时 | `backend/core/job_timeout_config.py:102` |
| `HOST_ID` | `` | ✅ | 运行时 | `backend/agent/host_registry.py:41` |
| `HOST_IP` | `-` | — | 测试 | `backend/agent/tests/test_agent.py:84` |
| `HOT_UPDATE_ABORT_POLL_INTERVAL_SECONDS` | `1.0` | ✅ | 运行时 | `backend/services/host_upgrade_gate.py:65` |
| `HOT_UPDATE_ABORT_POLL_TIMEOUT_SECONDS` | `45` | ✅ | 运行时 | `backend/services/host_upgrade_gate.py:62` |
| `JWT_SECRET_KEY` | `` | ✅ | 运行时 | `backend/core/security.py:23` |
| `LOG_BASE_DIR` | `data/logs` | ✅ | 运行时 | `backend/realtime/log_writer.py:19` |
| `LOG_LEVEL` | `INFO` | ✅ | 运行时 | `backend/agent/main.py:23` |
| `MAX_ADMISSION_REQUEUE_ATTEMPTS` | `3` | ✅ | 运行时 | `backend/core/settings/scheduler.py:135` |
| `MAX_PRECHECK_REENQUEUE_ATTEMPTS` | `1` | ✅ | 运行时 | `backend/core/settings/scheduler.py:134` |
| `MOUNT_POINTS` | `` | ✅ | 运行时 | `backend/agent/startup_identity.py:52` |
| `PATROL_RUNNING_HEARTBEAT_TIMEOUT_SECONDS` | `300` | ✅ | 运行时 | `backend/core/job_timeout_config.py:65` |
| `PATROL_STALL_BATCH_LIMIT` | `100` | ✅ | 运行时 | `backend/core/settings/scheduler.py:119` |
| `PATROL_STALL_MULTIPLIER` | `3` | ✅ | 运行时 | `backend/core/job_timeout_config.py:72` |
| `PLAN_RUN_RETENTION_BATCH_SIZE` | `100` | ✅ | 运行时 | `backend/core/settings/scheduler.py:151` |
| `PLAN_RUN_RETENTION_DAYS` | `3` | ✅ | 运行时 | `backend/core/settings/scheduler.py:139` |
| `POLL_INTERVAL` | `5` | ✅ | 运行时 | `backend/agent/startup_identity.py:147` |
| `POST_COMPLETION_GRACE_SECONDS` | `120` | ✅ | 运行时 | `backend/core/settings/scheduler.py:123` |
| `POST_COMPLETION_MAX_DEFER_SECONDS` | `-` | ✅ | 运行时 | `backend/core/settings/scheduler.py:124` |
| `PRECHECK_ACTIVE_STALE_SECONDS` | `180` | ✅ | 运行时 | `backend/core/job_timeout_config.py:88` |
| `PRECHECK_NOTIFY_DEBOUNCE_SECONDS` | `0.5` | — | 运行时 | `backend/services/precheck/notify.py:14` |
| `PRECHECK_QUEUE_STALE_SECONDS` | `90` | ✅ | 运行时 | `backend/core/job_timeout_config.py:84` |
| `PRECHECK_REAPER_INTERVAL_SECONDS` | `45` | ✅ | 运行时 | `backend/core/settings/scheduler.py:59` |
| `PROMETHEUS_MULTIPROC_DIR` | `-` | — | 运行时 | `backend/core/metrics.py:1735` |
| `PYTHONPATH` | `` | — | 测试 | `backend/agent/tests/test_firmware_cache_b10_u2.py:221` |
| `QUEUE_DEPTH_POLL_INTERVAL_SECONDS` | `15` | ✅ | 运行时 | `backend/core/settings/scheduler.py:58` |
| `RECONCILER_DRAIN_BATCH` | `20` | ✅ | 运行时 | `backend/core/settings/scheduler.py:43` |
| `RECONCILER_DRAIN_MAX_SECONDS` | `5.0` | ✅ | 运行时 | `backend/core/settings/scheduler.py:55` |
| `RECONCILER_INTERVAL_SECONDS` | `15` | ✅ | 运行时 | `backend/core/settings/scheduler.py:34` |
| `RECYCLER_BATCH_SIZE` | `200` | ✅ | 运行时 | `backend/core/settings/scheduler.py:117` |
| `REDIS_PING_TIMEOUT` | `3.0` | ✅ | 运行时 | `backend/core/task_queue.py:37` |
| `REDIS_URL` | `redis://localhost:6379/0` | ✅ | 运行时 | `backend/core/task_queue.py:66` |
| `RETENTION_CLEANUP_INTERVAL_SECONDS` | `3600` | ✅ | 运行时 | `backend/core/settings/scheduler.py:57` |
| `REVOKED_TOKEN_CLEANUP_INTERVAL_SECONDS` | `-` | ✅ | 运行时 | `backend/core/settings/scheduler.py:72` |
| `RUNNING_HEARTBEAT_TIMEOUT_SECONDS` | `900` | ✅ | 运行时 | `backend/core/job_timeout_config.py:58` |
| `RUN_RECYCLE_INTERVAL_SECONDS` | `30` | ✅ | 运行时 | `backend/core/settings/scheduler.py:32` |
| `RUN_REPORT_ALERT_ANR_THRESHOLD` | `1` | ✅ | 运行时 | `backend/services/report_service.py:54` |
| `RUN_REPORT_ALERT_CRASH_THRESHOLD` | `1` | ✅ | 运行时 | `backend/services/report_service.py:55` |
| `RUN_REPORT_ALERT_RESTART_THRESHOLD` | `2` | ✅ | 运行时 | `backend/services/report_service.py:56` |
| `RUN_REPORT_JIRA_PROJECT_KEY` | `STABILITY` | ✅ | 运行时 | `backend/services/report_service.py:57` |
| `RUN_REPORT_JIRA_TEMPLATE_JSON` | `` | ✅ | 运行时 | `backend/services/report_service.py:58` |
| `SAQ_CONCURRENCY` | `10` | ✅ | 运行时 | `backend/tasks/saq_worker.py:50` |
| `SAQ_ENQUEUE_WAIT_TIMEOUT` | `5.0` | ✅ | 运行时 | `backend/core/task_queue.py:36` |
| `SAQ_QUEUE_NAME` | `stp` | ✅ | 运行时 | `backend/core/task_queue.py:35` |
| `SCHEDULE_DEDUP_WINDOW_SECONDS` | `60` | ✅ | 运行时 | `backend/core/settings/scheduler.py:171` |
| `SCRIPT_PRESENCE_HISTORY_DAYS` | `30` | ✅ | 运行时 | `backend/core/settings/scheduler.py:109` |
| `SCRIPT_PRESENCE_SWEEP_CRON` | `30 9 * * *` | ✅ | 运行时 | `backend/core/settings/scheduler.py:107` |
| `SESSION_WATCHDOG_INTERVAL_SECONDS` | `15` | ✅ | 运行时 | `backend/core/settings/scheduler.py:33` |
| `SMTP_FROM` | `` | ✅ | 运行时 | `backend/services/notification_service.py:51` |
| `SMTP_HOST` | `` | ✅ | 运行时 | `backend/services/notification_service.py:47` |
| `SMTP_PASSWORD` | `` | ✅ | 运行时 | `backend/services/notification_service.py:50` |
| `SMTP_PORT` | `587` | ✅ | 运行时 | `backend/services/notification_service.py:48` |
| `SMTP_USER` | `` | ✅ | 运行时 | `backend/services/notification_service.py:49` |
| `SSH_CREDENTIALS_FERNET_KEY` | `` | ✅ | 运行时 | `backend/core/ssh_security.py:374` |
| `STEP_TRACE_STALL_BATCH_LIMIT` | `100` | ✅ | 运行时 | `backend/core/settings/scheduler.py:121` |
| `STEP_TRACE_STALL_SECONDS` | `3600` | ✅ | 运行时 | `backend/core/job_timeout_config.py:79` |
| `STP_ACCESS_LOG_FULL` | `-` | ✅ | 运行时 | `backend/core/logging_setup.py:65` |
| `STP_ADB_AUTO_REPAIR` | `0` | ✅ | 运行时 | `backend/agent/settings.py:213` |
| `STP_ADB_RECONNECT_AUTO` | `0` | ✅ | 运行时 | `backend/agent/settings.py:223` |
| `STP_ADB_RECONNECT_COOLDOWN_SECONDS` | `600` | ✅ | 运行时 | `backend/agent/settings.py:224` |
| `STP_ADB_REPAIR_COOLDOWN_SECONDS` | `300` | ✅ | 运行时 | `backend/agent/settings.py:214` |
| `STP_ADMIN_PASSWORD` | `` | ✅ | 运行时 | `backend/scripts/audit_stage_a_env.py:90` |
| `STP_ADMIN_USER` | `admin` | ✅ | 运行时 | `backend/scripts/audit_stage_a_env.py:95` |
| `STP_ADMISSION_AGING_MAX_BOOST` | `5` | ✅ | 运行时 | `backend/services/admission_pump.py:72` |
| `STP_ADMISSION_AGING_STEP_SECONDS` | `1800` | ✅ | 运行时 | `backend/services/admission_pump.py:71` |
| `STP_ADMISSION_PUMP_BATCH` | `5` | ✅ | 运行时 | `backend/services/admission_pump.py:67` |
| `STP_ADMISSION_PUMP_INTERVAL_SECONDS` | `5` | ✅ | 运行时 | `backend/core/settings/scheduler.py:99` |
| `STP_ADMISSION_RETRY_BACKOFF_SECONDS` | `30` | ✅ | 运行时 | `backend/services/admission_pump.py:68` |
| `STP_AEE_LOCAL_ROOT` | `-` | ✅ | 运行时 | `backend/agent/aee/paths.py:106` |
| `STP_AEE_MAX_CONCURRENT_BUGREPORTS` | `-` | ✅ | 运行时 | `backend/agent/aee/extraction_slot.py:62` |
| `STP_AEE_MAX_CONCURRENT_PULLS` | `-` | ✅ | 运行时 | `backend/agent/aee/extraction_slot.py:54` |
| `STP_AEE_NFS_ROOT` | `` | ✅ | 运行时 | `backend/agent/aee/paths.py:27` |
| `STP_AEE_SHARE_ADDRESS` | `` | ✅ | 运行时 | `backend/services/file_server_monitor.py:531` |
| `STP_AEE_SSD_FALLBACK_ROOT` | `-` | ✅ | 运行时 | `backend/agent/aee/paths.py:113` |
| `STP_AGENT_INSTALL_API_URL` | `` | ✅ | 运行时 | `backend/services/agent_installer.py:57` |
| `STP_AGENT_INSTALL_DIR` | `-` | — | 运行时 | `backend/agent/contracts/usb_power_isolation.py:39` |
| `STP_AGENT_MIN_VERSION` | `-` | ✅ | 运行时 | `backend/services/agent_version_gate.py:16` |
| `STP_AGENT_PIP_INDEX_URL` | `` | ✅ | 运行时 | `backend/services/host_updater.py:638` |
| `STP_AGENT_PRIV_CONF` | `-` | ✅ | 运行时 | `backend/agent/stp_agent_priv.py:559` |
| `STP_AGENT_RATE_LIMIT_REQUESTS` | `2000` | ✅ | 运行时 | `backend/api/middleware/limiter.py:32` |
| `STP_AGENT_REPORT_IP` | `-` | ✅ | 运行时 | `backend/agent/host_registry.py:16` |
| `STP_AGENT_SID_REGISTRY` | `` | ✅ | 运行时 | `backend/realtime/agent_sid_registry.py:42` |
| `STP_AGENT_SID_REGISTRY_TTL_SECONDS` | `-` | ✅ | 运行时 | `backend/realtime/agent_sid_registry.py:94` |
| `STP_AGENT_STATE_DB` | `` | ✅ | 运行时 | `backend/agent/aee/state_store.py:15` |
| `STP_AGENT_VERSION` | `unknown` | — | 运行时 | `backend/agent/script_verifier.py:133` |
| `STP_AGGREGATION_BATCH_LIMIT` | `500` | ✅ | 运行时 | `backend/services/plan_run_finalization.py:380` |
| `STP_AGGREGATION_DRAIN_MAX_ROUNDS` | `50` | ✅ | 运行时 | `backend/services/plan_run_finalization.py:383` |
| `STP_ALLOW_REGISTER` | `` | ✅ | 运行时 | `backend/core/settings/security.py:51` |
| `STP_ALLOW_UNSAFE_TEST_DATABASE_URL` | `` | — | 运行时 | `backend/core/db_url_guard.py:44` |
| `STP_API_DOCS_ENABLED` | `-` | ✅ | 运行时 | `backend/main.py:460` |
| `STP_ARTIFACT_DIGEST_CACHE` | `` | — | 运行时 | `backend/services/artifact_digest.py:49` |
| `STP_AUDIT_BACKEND` | `` | — | 运行时 | `backend/scripts/audit_stage_a_env.py:10` |
| `STP_AUDIT_ENV_FILE` | `-` | — | 运行时 | `backend/scripts/audit_stage_a_env.py:11` |
| `STP_BACKEND_DEDUP_SCAN_PYTHON` | `` | ✅ | 运行时 | `backend/services/dedup_scan.py:66` |
| `STP_BACKEND_DEDUP_SCAN_SCRIPT` | `` | ✅ | 运行时 | `backend/services/dedup_scan.py:67` |
| `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF` | `-` | ✅ | 运行时 | `backend/services/dedup/scan_result_gt_merge.py:208` |
| `STP_BACKEND_URL` | `http://127.0.0.1:8000` | — | 运行时 | `backend/scripts/batch_hot_update.py:1053` |
| `STP_BARRIER_MAX_WAIT_SECONDS` | `1800` | ✅ | 运行时 | `backend/agent/pipeline_engine.py:287` |
| `STP_BARRIER_PROGRESS_STALE_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/pipeline_engine.py:251` |
| `STP_BARRIER_TIMEOUT_SECONDS` | `600` | ✅ | 运行时 | `backend/agent/pipeline_engine.py:1782` |
| `STP_BUGREPORT_DEVICE_DEBOUNCE_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/aee/bugreport.py:60` |
| `STP_BUGREPORT_MAX_EVENT_AGE_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/aee/bugreport.py:47` |
| `STP_CONSOLE_CANCEL_TTL_SECONDS` | `-` | ✅ | 运行时 | `backend/realtime/console_registry.py:433` |
| `STP_CONSOLE_CONTROL_TICK_SECONDS` | `-` | ✅ | 运行时 | `backend/services/run_console.py:1033` |
| `STP_CONSOLE_REGISTRY` | `` | ✅ | 运行时 | `backend/realtime/console_registry.py:72` |
| `STP_CONSOLE_REGISTRY_TTL_SECONDS` | `-` | ✅ | 运行时 | `backend/realtime/console_registry.py:81` |
| `STP_CONTROL_PLANE_NODE_JOB` | `` | ✅ | 运行时 | `backend/services/file_server_monitor.py:529` |
| `STP_CONTROL_PLANE_STORAGE_ROOT` | `` | ✅ | 运行时 | `backend/agent/aee/paths.py:40` |
| `STP_COUNTER_RECONCILE_BATCH` | `200` | ✅ | 运行时 | `backend/core/settings/scheduler.py:131` |
| `STP_COUNTER_RECONCILE_INTERVAL_SECONDS` | `300` | ✅ | 运行时 | `backend/core/settings/scheduler.py:100` |
| `STP_COUNTER_RECONCILE_LOOKBACK_HOURS` | `48` | ✅ | 运行时 | `backend/core/settings/scheduler.py:130` |
| `STP_CSRF_ENABLED` | `1` | ✅ | 运行时 | `backend/api/middleware/csrf.py:37` |
| `STP_DASHBOARD_SUMMARY_PUSH_INTERVAL_SECONDS` | `-` | ✅ | 运行时 | `backend/services/dashboard_summary_publisher.py:65` |
| `STP_DB_IDLE_IN_TX_TIMEOUT_MS` | `30000` | ✅ | 运行时 | `backend/core/database.py:290` |
| `STP_DB_LOCK_TIMEOUT_MS` | `5000` | ✅ | 运行时 | `backend/core/database.py:291` |
| `STP_DEDUP_FIRST_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/scheduler.py:82` |
| `STP_DEDUP_FIRST_MIN_PLAN_RUN_ID` | `0` | ✅ | 运行时 | `backend/core/settings/scheduler.py:92` |
| `STP_DEDUP_FIRST_MTK_ALL_RUNS` | `False` | ✅ | 运行时 | `backend/core/settings/scheduler.py:91` |
| `STP_DEDUP_FIRST_PLAN_RUN_IDS` | `` | ✅ | 运行时 | `backend/core/settings/scheduler.py:86` |
| `STP_DEDUP_FIRST_UNISOC_ALL_RUNS` | `False` | ✅ | 运行时 | `backend/core/settings/scheduler.py:97` |
| `STP_DEDUP_FIRST_UNISOC_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/scheduler.py:95` |
| `STP_DEDUP_FIRST_UNISOC_MIN_PLAN_RUN_ID` | `0` | ✅ | 运行时 | `backend/core/settings/scheduler.py:98` |
| `STP_DEDUP_FIRST_UNISOC_PLAN_RUN_IDS` | `` | ✅ | 运行时 | `backend/core/settings/scheduler.py:96` |
| `STP_DEDUP_LOG_ENCODING` | `utf-8` | — | 运行时 | `backend/main.py:270` |
| `STP_DEDUP_PLACE` | `SH` | — | 运行时 | `backend/services/dedup_scan.py:84` |
| `STP_DEDUP_SCAN_TAG` | `` | ✅ | 运行时 | `backend/agent/scan_runner.py:605` |
| `STP_DEDUP_WORK_DIR` | `logs/dedup_uploads` | ✅ | 运行时 | `backend/api/routes/dedup.py:107` |
| `STP_DEVICE_DISK_SAMPLE_INTERVAL_SECONDS` | `300` | ✅ | 运行时 | `backend/agent/settings.py:228` |
| `STP_DEVICE_INFO_SAMPLE_INTERVAL_SECONDS` | `1800` | ✅ | 运行时 | `backend/agent/settings.py:236` |
| `STP_DEVICE_LOG_EVENT_ENABLED` | `-` | ✅ | 运行时 | `backend/agent/compat_supply_uploader.py:59` |
| `STP_DEVICE_SERIAL` | `-` | — | 测试 | `backend/agent/tests/test_pipeline_engine_script_action.py:96` |
| `STP_ENABLE_INPROCESS_SAQ` | `1` | ✅ | 运行时 | `backend/core/task_queue.py:92` |
| `STP_EVENT_UPLOADER_PRUNE_LOCAL` | `0` | ✅ | 运行时 | `backend/agent/event_uploader.py:712` |
| `STP_EXTRACT_BACKEND` | `` | — | 运行时 | `backend/scripts/jira_extract_run52.py:10` |
| `STP_FILE_SERVER_ADDRESS` | `` | ✅ | 运行时 | `backend/services/file_server_monitor.py:358` |
| `STP_FILE_SERVER_AGENT_FRESH_SECONDS` | `180` | ✅ | 运行时 | `backend/api/routes/stats.py:245` |
| `STP_FIRMWARE_CACHE_CLEANUP_INTERVAL_SECONDS` | `21600.0` | ✅ | 运行时 | `backend/agent/settings.py:325` |
| `STP_FIRMWARE_CACHE_DIR` | `` | ✅ | 运行时 | `backend/agent/settings.py:319` |
| `STP_FIRMWARE_CACHE_FALLBACK_DIR` | `` | ✅ | 运行时 | `backend/agent/settings.py:320` |
| `STP_FIRMWARE_CACHE_MAX_GB` | `60.0` | ✅ | 运行时 | `backend/agent/settings.py:322` |
| `STP_FIRMWARE_CACHE_MAX_PCT` | `30.0` | ✅ | 运行时 | `backend/agent/settings.py:323` |
| `STP_FIRMWARE_CACHE_RESERVE_GB` | `20.0` | ✅ | 运行时 | `backend/agent/settings.py:321` |
| `STP_FIRMWARE_CACHE_TTL_DAYS` | `14.0` | ✅ | 运行时 | `backend/agent/settings.py:324` |
| `STP_FIRMWARE_TRANSFER_MAX_HOSTS` | `2` | ✅ | 运行时 | `backend/core/settings/transfer.py:20` |
| `STP_FIRMWARE_TRANSFER_PERMIT_TTL_SECONDS` | `60` | ✅ | 运行时 | `backend/core/settings/transfer.py:21` |
| `STP_FIRMWARE_TRANSFER_PERMIT_WAIT_TIMEOUT_SECONDS` | `3600.0` | ✅ | 运行时 | `backend/agent/settings.py:326` |
| `STP_FIRMWARE_TRANSFER_UNREACHABLE_TIMEOUT_SECONDS` | `300.0` | ✅ | 运行时 | `backend/agent/settings.py:327` |
| `STP_FLASH_FIRMWARE_ROOT` | `-` | ✅ | 测试 | `backend/agent/tests/test_flash_firmware_v131.py:62` |
| `STP_FLASH_LANE_CONCURRENCY` | `1` | — | 运行时 | `backend/core/settings/scheduler.py:126` |
| `STP_FLASH_TOOL_DIR` | `-` | — | 测试 | `backend/agent/tests/test_required_tools_d7.py:299` |
| `STP_HDD_SPILL_CATCHUP_INTERVAL` | `30.0` | ✅ | 运行时 | `backend/agent/settings.py:128` |
| `STP_HDD_SPILL_CRITICAL_BATCH` | `100` | ✅ | 运行时 | `backend/agent/settings.py:127` |
| `STP_HDD_SPILL_CRITICAL_PCT` | `98.0` | ✅ | 运行时 | `backend/agent/settings.py:126` |
| `STP_HEARTBEAT_INTERVAL_BASE` | `20` | ✅ | 运行时 | `backend/services/agent_host_heartbeat.py:33` |
| `STP_HEARTBEAT_INTERVAL_MAX` | `120` | ✅ | 运行时 | `backend/agent/settings.py:210` |
| `STP_HEARTBEAT_INTERVAL_MIN` | `10` | ✅ | 运行时 | `backend/agent/settings.py:209` |
| `STP_HOST_MAINTENANCE_TTL_SECONDS` | `` | ✅ | 运行时 | `backend/services/host_maintenance.py:54` |
| `STP_INITIAL_ADMIN_PASSWORD` | `` | — | 运行时 | `backend/scripts/bootstrap_admin.py:34` |
| `STP_INITIAL_ADMIN_USER` | `` | — | 运行时 | `backend/scripts/bootstrap_admin.py:33` |
| `STP_JIRA_BASE_URL` | `-` | ✅ | 运行时 | `backend/services/jira_project_key.py:36` |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_LOCK_DIR` | `/tmp/stp-jira-handoff-dec-extract` | ✅ | 运行时 | `backend/core/settings/jira_handoff_export.py:23` |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_MAX_CONCURRENT` | `1` | ✅ | 运行时 | `backend/core/settings/jira_handoff_export.py:22` |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_MIN_FREE_MB` | `512` | ✅ | 运行时 | `backend/core/settings/jira_handoff_export.py:32` |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_NICE` | `15` | ✅ | 运行时 | `backend/core/settings/jira_handoff_export.py:30` |
| `STP_JIRA_HANDOFF_DEC_EXTRACT_WORK_DIR` | `-` | ✅ | 运行时 | `backend/core/settings/jira_handoff_export.py:28` |
| `STP_JIRA_HANDOFF_EXPORT_ROOT` | `/mnt/jxtinno-sonic` | ✅ | 运行时 | `backend/core/settings/jira_handoff_export.py:19` |
| `STP_JIRA_HANDOFF_VENDOR_PATH_PREFIX` | `/home/jxtinno/sonic_tinno` | ✅ | 运行时 | `backend/core/settings/jira_handoff_export.py:20` |
| `STP_JIRA_TOKEN` | `-` | ✅ | 运行时 | `backend/services/jira_project_key.py:39` |
| `STP_JOB_WORKER_POOL_SIZE` | `50` | ✅ | 运行时 | `backend/agent/job_runtime.py:112` |
| `STP_LEGACY_LOG_STORAGE_ROOT` | `-` | ✅ | 运行时 | `backend/core/storage_root.py:30` |
| `STP_LOCAL_DISK_MONITOR_INTERVAL_SECONDS` | `300.0` | ✅ | 运行时 | `backend/agent/settings.py:131` |
| `STP_LOCAL_DISK_SPILL_TARGET` | `70.0` | ✅ | 运行时 | `backend/agent/settings.py:133` |
| `STP_LOCAL_DISK_SPILL_THRESHOLD` | `80.0` | ✅ | 运行时 | `backend/agent/settings.py:132` |
| `STP_LOG_ARCHIVE_GRACE_SECONDS` | `1800.0` | ✅ | 运行时 | `backend/agent/settings.py:135` |
| `STP_LOG_ARCHIVE_INTERVAL_SECONDS` | `3600.0` | ✅ | 运行时 | `backend/agent/settings.py:134` |
| `STP_LOG_LEVEL` | `-` | ✅ | 运行时 | `backend/core/logging_setup.py:131` |
| `STP_LOG_RATE_LIMIT_BASE` | `200` | ✅ | 运行时 | `backend/services/agent_host_heartbeat.py:35` |
| `STP_LOG_RATE_LIMIT_MIN` | `20` | ✅ | 运行时 | `backend/services/agent_host_heartbeat.py:36` |
| `STP_MANUAL_NETWORK_DEFAULT_TTL_SECONDS` | `14400` | ✅ | 运行时 | `backend/core/settings/network_supply.py:21` |
| `STP_MANUAL_NETWORK_MAX_TTL_SECONDS` | `86400` | ✅ | 运行时 | `backend/core/settings/network_supply.py:22` |
| `STP_MAX_CLAIM_SLOTS` | `-` | ✅ | 运行时 | `backend/agent/capacity_reporter.py:161` |
| `STP_MAX_CONCURRENT_OPERATIONS` | `-` | ✅ | 运行时 | `backend/agent/operation_scheduler.py:40` |
| `STP_METRICS_AUTH_REQUIRED` | `1` | ✅ | 运行时 | `backend/api/routes/metrics.py:641` |
| `STP_NFS_ROOT` | `-` | ✅ | 测试 | `backend/agent/tests/test_pipeline_engine_script_action.py:69` |
| `STP_NOTIFY_SAQ_RETRIES` | `-` | — | 运行时 | `backend/services/notification_service.py:99` |
| `STP_NOTIFY_SAQ_TIMEOUT_S` | `-` | ✅ | 运行时 | `backend/services/notification_service.py:102` |
| `STP_PACKAGES_ROOT` | `-` | ✅ | 运行时 | `backend/services/script_catalog.py:322` |
| `STP_PHASE_BARRIER_ENABLED` | `1` | ✅ | 运行时 | `backend/agent/job_runner.py:332` |
| `STP_PLATFORM_NAME` | `Stability Test Platform` | ✅ | 运行时 | `backend/api/routes/settings.py:19` |
| `STP_PRECHECK_VERIFY_CONCURRENCY` | `5` | ✅ | 运行时 | `backend/services/precheck/__init__.py:16` |
| `STP_PROMETHEUS_URL` | `-` | ✅ | 运行时 | `backend/services/file_server_monitor.py:178` |
| `STP_RECOVERY_SYNC_INTERVAL_SECONDS` | `60` | ✅ | 运行时 | `backend/agent/recovery_runtime.py:155` |
| `STP_RUN_CONSOLE_CANCEL_WAIT_SECONDS` | `-` | ✅ | 运行时 | `backend/services/run_console.py:310` |
| `STP_RUN_CONSOLE_LOG_ROOT` | `logs/console` | ✅ | 运行时 | `backend/main.py:269` |
| `STP_RUN_CONSOLE_REPLAY_MAX_LINES` | `-` | ✅ | 运行时 | `backend/services/run_console.py:296` |
| `STP_RUN_CONSOLE_TERMINAL_RETENTION_SECONDS` | `-` | ✅ | 运行时 | `backend/services/run_console.py:300` |
| `STP_SCAN_ROUND_INTERVAL_SECONDS` | `21600` | ✅ | 运行时 | `backend/core/settings/scheduler.py:76` |
| `STP_SCAN_ROUND_MERGE_MAX_ATTEMPTS` | `3` | ✅ | 运行时 | `backend/core/settings/scheduler.py:78` |
| `STP_SCAN_ROUND_REPORT_WAIT_SECONDS` | `7200` | ✅ | 运行时 | `backend/core/settings/scheduler.py:77` |
| `STP_SCAN_ROUND_SHADOW_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/scheduler.py:75` |
| `STP_SCHEDULER_LEADER_ELECTION` | `1` | ✅ | 运行时 | `backend/core/leader_election.py:51` |
| `STP_SCRIPT_CATALOG_VERSION_CACHE_TTL` | `-` | ✅ | 运行时 | `backend/services/script_catalog_version.py:51` |
| `STP_SCRIPT_RUNTIME_ROOT` | `-` | ✅ | 运行时 | `backend/api/routes/scripts.py:229` |
| `STP_SCRIPT_SOURCE` | `-` | — | 测试 | `backend/agent/tests/test_pipeline_engine_script_action.py:385` |
| `STP_SIGNAL_LINK_RECONCILE_BATCH` | `200` | ✅ | 运行时 | `backend/core/settings/scheduler.py:132` |
| `STP_SIGNAL_LINK_RECONCILE_INTERVAL_SECONDS` | `300` | ✅ | 运行时 | `backend/core/settings/scheduler.py:101` |
| `STP_SKIP_INFRA_CHECK` | `0` | ✅ | 运行时 | `backend/main.py:278` |
| `STP_SMOKE_HOST_ID` | `` | — | 运行时 | `backend/scripts/sprint4_real_device_verify.py:48` |
| `STP_SMOKE_ORIGIN` | `http://localhost:5173` | — | 运行时 | `backend/scripts/audit_stage_a_env.py:88` |
| `STP_SMTP_TIMEOUT_SECONDS` | `15` | ✅ | 运行时 | `backend/services/notification_service.py:56` |
| `STP_SOCKETIO_REDIS_ADAPTER` | `0` | ✅ | 运行时 | `backend/realtime/socketio_redis.py:35` |
| `STP_SOCKETIO_REDIS_CHANNEL` | `-` | ✅ | 运行时 | `backend/realtime/socketio_redis.py:39` |
| `STP_SSH_KNOWN_HOSTS` | `` | ✅ | 运行时 | `backend/core/ssh_security.py:93` |
| `STP_SSH_LOG_ROOTS` | `-` | ✅ | 运行时 | `backend/core/ssh_security.py:105` |
| `STP_STEP_LOG_STREAM` | `1` | ✅ | 运行时 | `backend/agent/mq/producer.py:22` |
| `STP_STEP_PARAMS` | `-` | — | 测试 | `backend/agent/tests/test_flash_firmware_b10_u4.py:193` |
| `STP_STEP_STALL_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/pipeline_engine.py:342` |
| `STP_STEP_WALL_CLOCK_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/pipeline_engine.py:174` |
| `STP_STORAGE_NODE_JOB` | `` | ✅ | 运行时 | `backend/services/file_server_monitor.py:533` |
| `STP_TERMINAL_BULKHEAD_CONCURRENCY` | `-` | ✅ | 运行时 | `backend/core/terminal_bulkhead.py:75` |
| `STP_TERMINAL_BULKHEAD_WAIT_MS` | `-` | ✅ | 运行时 | `backend/core/terminal_bulkhead.py:76` |
| `STP_TEST_NATS_URL` | `` | — | 测试 | `backend/tests/test_admission_v2.py:986` |
| `STP_TEST_S3_ACCESS_KEY` | `stp_v2_dev_admin` | — | 测试 | `backend/tests/test_artifacts_v2_api.py:314` |
| `STP_TEST_S3_ENDPOINT` | `` | — | 测试 | `backend/tests/test_artifacts_v2_api.py:303` |
| `STP_TEST_S3_SECRET_KEY` | `stp_v2_dev_secret_key` | — | 测试 | `backend/tests/test_artifacts_v2_api.py:318` |
| `STP_TIMEZONE` | `Asia/Shanghai` | ✅ | 运行时 | `backend/api/routes/settings.py:20` |
| `STP_TOOL_MANIFEST` | `-` | ✅ | 运行时 | `backend/api/routes/scripts.py:224` |
| `STP_TRUSTED_PROXIES` | `-` | ✅ | 运行时 | `backend/core/limiter.py:57` |
| `STP_UI_RATE_LIMIT_REQUESTS` | `3000` | ✅ | 运行时 | `backend/api/middleware/limiter.py:31` |
| `STP_UNISOC_LOG_SCAN_POLL_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/unisoc_scan_runner.py:430` |
| `STP_USBNET_GRANT_SIGNING_KEY` | `` | ✅ | 运行时 | `backend/core/settings/network_supply.py:19` |
| `STP_USBNET_GRANT_TTL_SECONDS` | `900` | ✅ | 运行时 | `backend/core/settings/network_supply.py:20` |
| `STP_USB_NET_ADB_RECONNECT_TIMEOUT_SECONDS` | `20` | — | 运行时 | `backend/agent/settings.py:392` |
| `STP_USB_NET_DNS_PROBE_HOST` | `www.baidu.com` | — | 运行时 | `backend/agent/settings.py:389` |
| `STP_USB_NET_ENABLED` | `False` | ✅ | 运行时 | `backend/agent/settings.py:386` |
| `STP_USB_NET_GRANT_RENEW_MARGIN_SECONDS` | `180` | — | 运行时 | `backend/agent/settings.py:393` |
| `STP_USB_NET_HEAL_BACKOFF_BASE_SECONDS` | `10.0` | — | 运行时 | `backend/agent/settings.py:395` |
| `STP_USB_NET_HEAL_MAX_FAILURES` | `3` | — | 运行时 | `backend/agent/settings.py:394` |
| `STP_USB_NET_HTTP_PROBE_URL` | `http://connect.rom.miui.com/generate_204` | — | 运行时 | `backend/agent/settings.py:390` |
| `STP_USB_NET_LEDGER_PATH` | `` | — | 运行时 | `backend/agent/settings.py:388` |
| `STP_USB_NET_PRIV_BIN` | `/usr/local/sbin/stp-agent-priv` | — | 运行时 | `backend/agent/settings.py:387` |
| `STP_USB_NET_PROBE_TIMEOUT_SECONDS` | `5` | — | 运行时 | `backend/agent/settings.py:391` |
| `STP_V2_ADMISSION_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:75` |
| `STP_V2_ADMISSION_WALL_BUDGET_SECONDS` | `15.0` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:76` |
| `STP_V2_DELIVERY_EXPORTER_TOKEN` | `` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:111` |
| `STP_V2_DELIVERY_EXPORT_CLAIM_TTL_SECONDS` | `1800` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:114` |
| `STP_V2_DELIVERY_EXPORT_PRESIGN_TTL_SECONDS` | `900` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:113` |
| `STP_V2_DELIVERY_EXPORT_SUBJECT` | `stp.jobs.delivery.export` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:115` |
| `STP_V2_DELIVERY_EXPORT_VENDOR_PREFIX` | `/home/jxtinno` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:112` |
| `STP_V2_HOST_CAPABILITY_MAX_AGE_SECONDS` | `180` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:81` |
| `STP_V2_LOG_FUNNEL_ACK_WAIT_SECONDS` | `60` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:104` |
| `STP_V2_LOG_FUNNEL_BATCH_SIZE` | `16` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:103` |
| `STP_V2_LOG_FUNNEL_CONSUMER_NAME` | `v2-cp-log-funnel` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:102` |
| `STP_V2_LOG_FUNNEL_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:101` |
| `STP_V2_LOG_FUNNEL_GRANT_TTL_SECONDS` | `900` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:105` |
| `STP_V2_NATS_CONNECT_TIMEOUT_SECONDS` | `5.0` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:22` |
| `STP_V2_NATS_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:19` |
| `STP_V2_NATS_KV_PRESENCE_TTL_SECONDS` | `45` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:23` |
| `STP_V2_NATS_STREAM_MAX_BYTES` | `2147483648` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:24` |
| `STP_V2_NATS_TOKEN` | `` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:21` |
| `STP_V2_NATS_URL` | `nats://127.0.0.1:4222` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:20` |
| `STP_V2_OBJECT_STORE_ACCESS_KEY` | `` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:36` |
| `STP_V2_OBJECT_STORE_BUCKET_CUSTOM_ARTIFACTS` | `stp-custom-artifacts` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:48` |
| `STP_V2_OBJECT_STORE_BUCKET_EVIDENCE` | `stp-evidence` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:47` |
| `STP_V2_OBJECT_STORE_BUCKET_FIRMWARE` | `stp-firmware` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:45` |
| `STP_V2_OBJECT_STORE_BUCKET_TOOLS` | `stp-tools` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:46` |
| `STP_V2_OBJECT_STORE_CUSTOM_TTL_DAYS` | `14` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:49` |
| `STP_V2_OBJECT_STORE_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:33` |
| `STP_V2_OBJECT_STORE_ENDPOINT` | `127.0.0.1:9000` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:34` |
| `STP_V2_OBJECT_STORE_MAX_UPLOAD_BYTES` | `4294967296` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:41` |
| `STP_V2_OBJECT_STORE_PRESIGN_TTL_SECONDS` | `900` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:40` |
| `STP_V2_OBJECT_STORE_PUBLIC_ENDPOINT` | `` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:35` |
| `STP_V2_OBJECT_STORE_REGION` | `us-east-1` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:39` |
| `STP_V2_OBJECT_STORE_SECRET_KEY` | `` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:37` |
| `STP_V2_OBJECT_STORE_SECURE` | `False` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:38` |
| `STP_V2_TELEMETRY_KV_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:69` |
| `STP_V2_TELEMETRY_PG_FALLBACK_INTERVAL_SECONDS` | `240` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:70` |
| `STP_V2_WS_ENABLED` | `False` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:91` |
| `STP_V2_WS_HEARTBEAT_SECONDS` | `25` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:92` |
| `STP_V2_WS_MAX_ROOMS_PER_CONN` | `32` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:93` |
| `STP_V2_WS_SEND_QUEUE_SIZE` | `256` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:94` |
| `STP_V2_WS_SUBJECT_PREFIX` | `stp.ui` | ✅ | 运行时 | `backend/core/settings/v2_infra.py:95` |
| `STP_VERIFY_BACKEND` | `` | — | 运行时 | `backend/scripts/smoke_jira_api.py:11` |
| `STP_WATCHER_AEE_RECONCILE_BURST_INTERVAL_SECONDS` | `60` | ✅ | 运行时 | `backend/agent/bootstrap_subsystems.py:175` |
| `STP_WATCHER_AEE_RECONCILE_BURST_ROUNDS` | `5` | ✅ | 运行时 | `backend/agent/bootstrap_subsystems.py:176` |
| `STP_WATCHER_AEE_RECONCILE_ENABLED` | `true` | ✅ | 运行时 | `backend/agent/bootstrap_subsystems.py:173` |
| `STP_WATCHER_AEE_RECONCILE_HOSTS` | `` | — | 运行时 | `backend/agent/aee/reconciler.py:196` |
| `STP_WATCHER_AEE_RECONCILE_INTERVAL_SECONDS` | `180` | ✅ | 运行时 | `backend/agent/bootstrap_subsystems.py:174` |
| `STP_WATCHER_AEE_SUBDIR_LAYOUT` | `stp` | ✅ | 运行时 | `backend/agent/aee/paths.py:199` |
| `STP_WATCHER_ENABLED` | `true` | ✅ | 运行时 | `backend/agent/agent_application.py:47` |
| `STP_WATCHER_PLAN_DEFAULT` | `true` | ✅ | 运行时 | `backend/agent/agent_application.py:48` |
| `STP_WATCHER_UNISOC_INOTIFYD` | `true` | ✅ | 运行时 | `backend/agent/job_session.py:332` |
| `STP_XHCI_AUTO_REBIND` | `0` | ✅ | 运行时 | `backend/agent/settings.py:218` |
| `STP_XHCI_AUTO_REBIND_HOSTS` | `` | ✅ | 运行时 | `backend/agent/settings.py:219` |
| `SUDO_GID` | `` | — | 运行时 | `backend/agent/stp_agent_priv.py:395` |
| `SUDO_UID` | `` | — | 运行时 | `backend/agent/stp_agent_priv.py:246` |
| `SUDO_USER` | `-` | — | 运行时 | `backend/agent/stp_agent_priv.py:252` |
| `TESTING` | `-` | ✅ | 运行时 | `backend/core/agent_secret.py:15` |
| `TEST_DATABASE_URL` | `` | ✅ | 运行时 | `backend/scripts/check_schema_sync.py:160` |
| `UNCONFIRMED_CLAIM_TIMEOUT_SECONDS` | `120` | — | 运行时 | `backend/core/job_timeout_config.py:115` |
| `UNKNOWN_GRACE_SECONDS` | `300` | ✅ | 运行时 | `backend/core/job_timeout_config.py:108` |
| `WATCHER_BATCH_INTERVAL_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/watcher/policy.py:144` |
| `WATCHER_EXIT_DRAIN_TIMEOUT_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/watcher/policy.py:165` |
| `WATCHER_LOG_LEVEL` | `-` | ✅ | 运行时 | `backend/agent/watcher/policy.py:162` |
| `WATCHER_NFS_QUOTA_MB` | `-` | ✅ | 运行时 | `backend/agent/watcher/policy.py:150` |
| `WATCHER_ON_UNAVAILABLE` | `-` | ✅ | 运行时 | `backend/agent/watcher/policy.py:138` |
| `WATCHER_PULL_TIMEOUT_SECONDS` | `-` | ✅ | 运行时 | `backend/agent/watcher/policy.py:156` |
| `WS_TOKEN` | `` | ✅ | 运行时 | `backend/realtime/socketio_server.py:97` |

### 内部声明（未进运维模板，含理由）

| 变量 | 理由 |
|---|---|
| `FAKE_TAR_SLEEP` | 测试夹具（模拟 tar 耗时），无常驻配置语义 |
| `FINISHTEST_ENTRY` | 测试夹具：SIGTERM 子进程 e2e 的入口脚本路径交接 |
| `FINISHTEST_MARKER` | 测试夹具：同上，_mk_result_tmpdir 登记完成的标记文件 |
| `FINISHTEST_TMP` | 测试夹具：同上，results_dir 落点的临时根 |
| `FLASH_LANE_HANDOFF_GRACE_SECONDS` | 同主机刷机队列交接期 #3976 pending_timeout 推迟宽限（ADR-0069 D4.3 / #4276 默认 180s，内部调度参数） |
| `HOST_IP` | 测试注入的 host 身份；生产由 Agent 自行解析 |
| `PRECHECK_NOTIFY_DEBOUNCE_SECONDS` | precheck 通知去抖：实现细节（防重复推送），不属运维旋钮 |
| `PROMETHEUS_MULTIPROC_DIR` | prometheus_client 多进程约定键（第三方；仅用于启动期自检，非本平台配置） |
| `PYTHONPATH` | 脚本子进程环境拼装：继承父进程 PYTHONPATH 并前置 agent 目录（非配置项） |
| `STP_AGENT_INSTALL_DIR` | PipelineEngine 注入脚本子进程的 Agent 安装根（隔离标记路径等内部契约，非运维配置） |
| `STP_AGENT_VERSION` | hot-update 写入的版本标记（派生值，不自设） |
| `STP_ALLOW_UNSAFE_TEST_DATABASE_URL` | 测试守卫逃生门：仅本地测试库用，生产禁止设置 |
| `STP_ARTIFACT_DIGEST_CACHE` | 制品摘要缓存的紧急关闭开关（内部实现细节） |
| `STP_AUDIT_BACKEND` | 一次性诊断脚本（audit_stage_a_env / preflight_control_plane）的 `--backend` 等价项；刻意无内置默认地址（不硬编码生产地址） |
| `STP_AUDIT_ENV_FILE` | 同上脚本的 `--env-file` 等价项（被审计的 .env 路径），非部署环境配置 |
| `STP_BACKEND_URL` | 一次性运维脚本（batch_hot_update）的控制面地址覆盖，默认本机 `127.0.0.1:8000` |
| `STP_DEDUP_LOG_ENCODING` | 去重日志文件编码（locale 细节，跟随机型） |
| `STP_DEDUP_PLACE` | 去重扫描写入的站点标签（元数据；由采集侧脚本语境决定） |
| `STP_DEVICE_SERIAL` | 脚本运行时注入：Agent 为脚本进程注入设备序列号 |
| `STP_EXTRACT_BACKEND` | 一次性提取脚本（jira_extract_run52）的 `--backend` 等价项，无内置默认地址 |
| `STP_FLASH_LANE_CONCURRENCY` | 同主机刷机流水线通道并发上限 K（ADR-0069 / #4276 首期默认 1，满足 D6 前置验证前不开放界面调参） |
| `STP_FLASH_TOOL_DIR` | 工具目录注入键：引擎按脚本包 requires_tools 声明逐步注入（ADR-0051 v1.7 D7）；hot-update 渲染已撤（D7 第 4 片，台账结项），运维不配置 |
| `STP_INITIAL_ADMIN_PASSWORD` | 站点安装链 S3 受控首管理员引导的一次性入参（tools/site_config 以子进程环境注入，密码只经环境）；刻意不进 .env 模板，避免凭据落盘 |
| `STP_INITIAL_ADMIN_USER` | 同 STP_INITIAL_ADMIN_PASSWORD（受控首管理员引导的用户名入参） |
| `STP_NOTIFY_SAQ_RETRIES` | 读取点仅存在于测试（断言 _int_env 行为） |
| `STP_SCRIPT_SOURCE` | 只写给脚本子进程的观测变量（package|tree），Agent 自身不读（非配置项） |
| `STP_SMOKE_HOST_ID` | 真机冒烟脚本（sprint4_real_device_verify）的 `--host-id` 等价项，无内置默认 |
| `STP_SMOKE_ORIGIN` | 测试用：smoke 夹具断言 origin |
| `STP_STEP_PARAMS` | 脚本运行时注入：步骤参数 JSON（Agent→脚本协议） |
| `STP_POWER_CYCLE_ABORT_FD` | 仅由 Python Agent 为宿主 ADB 收尾子进程注入。普通中止时为私有套接字描述符，供每轮只读核实和提交前校验当前执行权。`normal` 保留常规收尾，`denied` 禁止设备访问。运维不配置。 |
| `STP_TEST_NATS_URL` | 仅 V2 NATS JetStream 实机容器集成测试使用的隔离地址开关，非部署配置 |
| `STP_TEST_S3_ACCESS_KEY` | 仅 V2 S3 对象存储实机容器集成测试使用的开关凭据，非部署配置 |
| `STP_TEST_S3_ENDPOINT` | 仅 V2 S3 对象存储实机容器集成测试使用的隔离端点开关，非部署配置 |
| `STP_TEST_S3_SECRET_KEY` | 仅 V2 S3 对象存储实机容器集成测试使用的开关凭据，非部署配置 |
| `STP_USB_NET_ADB_RECONNECT_TIMEOUT_SECONDS` | USB 反向供网切换 RNDIS 后等待 ADB 重连上限（ADR-0066 B13-U4 内部默认 20s） |
| `STP_USB_NET_DNS_PROBE_HOST` | USB 反向供网 usb0 业务出口 DNS 探测目标（ADR-0066 B13-U4 内部默认） |
| `STP_USB_NET_GRANT_RENEW_MARGIN_SECONDS` | USB 反向供网短期 usbnet_grant 提前续签余量（ADR-0066 B13-U4 内部默认 180s） |
| `STP_USB_NET_HEAL_BACKOFF_BASE_SECONDS` | USB 反向供网单机自愈失败指数退避基数（ADR-0066 B13-U4 内部默认 10s） |
| `STP_USB_NET_HEAL_MAX_FAILURES` | USB 反向供网单机连续自愈失败熔断次数上限（ADR-0066 B13-U4 内部默认 3） |
| `STP_USB_NET_HTTP_PROBE_URL` | USB 反向供网 usb0 业务出口 HTTP 探测 URL（ADR-0066 B13-U4 内部默认） |
| `STP_USB_NET_LEDGER_PATH` | USB 反向供网 Agent 本地受控设备台账路径覆盖（未设时派生自 STATE_DB / BASE_DIR） |
| `STP_USB_NET_PRIV_BIN` | 提权 wrapper 路径覆盖（默认 /usr/local/sbin/stp-agent-priv） |
| `STP_USB_NET_PROBE_TIMEOUT_SECONDS` | USB 反向供网单次出口探测超时上限（ADR-0066 B13-U4 内部默认 5s） |
| `STP_VERIFY_BACKEND` | 冒烟/校验脚本（smoke_jira_api / sprint4_real_device_verify）的 `--backend` 等价项，无内置默认地址 |
| `STP_WATCHER_AEE_RECONCILE_HOSTS` | 目标机本地选择性对账清单（现场排障临时用，默认空=全量） |
| `SUDO_GID` | sudo 调用时由系统注入（stp_agent_priv） |
| `SUDO_UID` | sudo 调用时由系统注入（stp_agent_priv） |
| `SUDO_USER` | sudo 调用时由系统注入（stp_agent_priv；SUDO_UID 缺失时的兜底） |
| `UNCONFIRMED_CLAIM_TIMEOUT_SECONDS` | 未确认认领快速回收阈值（#3931：reconciler Check 2b 内部防孤儿超时，默认 120s，不属常规运维模板项） |

<!-- env-inventory:end -->





















