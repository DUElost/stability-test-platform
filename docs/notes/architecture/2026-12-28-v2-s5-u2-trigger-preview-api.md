# V2-S5 U2：/api/v2/triggers/{catalog,devices,preview} 纯异步触发接口与不可变确认指纹

Status: implemented
Class: architecture
Date: 2026-12-28
Requirement: `V2-S5-U2`（#4683 v1.2 / #4686）
Related ADRs: [ADR-0058](../../adr/ADR-0058-planned-batch-execution.md), [ADR-0059](../../adr/ADR-0059-contract-and-sop-writing-conventions.md), [ADR-0061](../../adr/ADR-0061-device-return-contract.md), [ADR-0066](../../adr/ADR-0066-unified-network-supply-and-usb-net.md), [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md), [ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)

- **批次 / 单元**：批次 `V2-S5`（Track B）U2（#4683 v1.2 / #4686）
- **范围**：严格限定 9 个路径（`backend/api/schemas/trigger_v2.py`、`backend/services/trigger_v2.py`、`backend/api/routes/trigger_v2.py`、`backend/main.py`、`tests/test_v2_async_auth_dependencies.py`、`contracts/openapi/openapi.json`、`frontend/src/utils/api/generated/schema.d.ts`、`backend/tests/test_trigger_v2_preview.py`、本 Agent Note）；零新表与 Alembic 迁移、零改动 `frontend/src/utils/api/types.ts`、未实现 `POST /api/v2/triggers/dispatch`（归 U3）。

## Decision

按 #4683 v1.2 与 Gate-0 硬约束 H1 / H3 落地无前端 Agent 的三个只读/干跑端点，保持现网 V1 零暴露、零 DB 写入：

1. **纯异步接口与开关门禁（`backend/api/routes/trigger_v2.py`、`backend/services/trigger_v2.py`）**：
   - 路由前缀 `/api/v2/triggers`、tag `triggers-v2`，仅暴露 `GET /catalog`、`GET /devices`、`POST /preview`；全部强制 `Depends(get_async_db)` 与 `Depends(get_current_active_user_async)`，返回 `ApiResponse[具体模型]`，不新增 admin-only GET。
   - `is_trigger_v2_enabled()` 复用 `is_admission_v2_enabled() and is_nats_enabled()`。`STP_V2_*=0` 时 `catalog` / `devices` 返回 HTTP 200 + `v2_enabled=false` 降级结构且零 NATS 连接/查询（也不查 DB）；`preview` 抛出 `TriggerV2Error(503, "V2_TRIGGER_DISABLED")`。
2. **独立收窄脱敏白名单（`backend/services/trigger_v2.py`）**：
   - 未复用 `resource_pool.py::PUBLIC_CONFIG_KEYS`。`catalog` 只输出项目摘要、专项（registry 合并）、活跃脚本版本（不含 `nfs_path`）、活跃 `wifi` 网络池安全字段（`id`/`name`/`resource_type`/`egress`/`ssid`/`band`/`max_devices_per_host`/`max_concurrent_devices`/`active_devices`/`available_capacity`）与 MTBF 套件摘要；文本字段额外经 IP/CIDR/URL 脱敏。
   - `devices` 以 `Device`/`Host`/`DeviceLease`/`DeviceReturnDebt`/`PlanRunTargetDevice` 聚合实时可用性，并在 NATS 就绪时可选读取 `host_capabilities` KV 补充主机 V2 能力与 `vbus_slot_count`；`MAINTENANCE` 设备/租约与任一 open `DeviceReturnDebt`（含 `flash_integrity`）统一标记 `device_return_debt_open` 不可用；不输出 `Host.ip`/`ip_address`/`router_ip`/密码/`nats://`。
3. **preview 编译、硬门禁与不可变指纹（`backend/services/trigger_v2.py`、`backend/api/schemas/trigger_v2.py`）**：
   - 支持 `mode="declarative"` 与 `mode="plan_id"`（V1 `init`/`patrol`/`teardown` 派生到规范六阶段）；`plan_id` 模式加载 `Plan` 后先调用 `plan_contract.is_v2_trigger_anchor_plan(plan)`，命中系统锚点返回 HTTP 422 `SYSTEM_V2_ANCHOR_PLAN_FORBIDDEN`。
   - 统一经 U1b `admission_v2.compile_v2_steps` 规范化输出 `v2_steps`（`step_id`、规范 Proto `stage` 枚举名、`sort_order`、`enabled`、`action_kind`、`action_name`、`action_version`、裸 `action=<kind>:<name>`、`params` dict），并断言输出无 `@version`、无 `params_json`、`builtin:stop_process` 显式携带同源 `obligation_family`（校验于 `device_return.OBLIGATION_FAMILIES`）。
   - U1b C1：递归拒绝步骤参数中的凭据类键（`password`/`passwd`/`pwd`/`secret`/`token`/`credential`/`api_key`/`private_key`），凭据永不进入 `plan_snapshot` 或 `run_context`；`network_pool_id` 仅落位 `plan_snapshot` 顶层（步骤参数携带直接 422）；目标池仅接受活跃 `wifi` 池，`usb_net` 池统一返回 422 `V2_TRIGGER_USBNET_POOL_UNSUPPORTED`，启用网络供给时自动补齐 Stage 5A `script:teardown_network`。
   - 高危门禁：稳定性专项（`requires_standard_presteps=True`）Stage 2 默认注入 `script:sync_device_time@1.0.1`（`params={"timezone": "Asia/Shanghai"}`）并校验活跃脚本版本存在；Stage 1 刷机步骤强制显式 `firmware_object_key` + 64-hex `firmware_manifest_sha256`，VBUS 刷机强制显式 `vbus_slot`；MTBF 专项/`mtbf_*` 步骤强制显式 `suite_id`；任何 `skip_disarm` 入参（顶层或步骤参数）返回 422 `SKIP_DISARM_FORBIDDEN`；目标设备 `MAINTENANCE` 租约/状态或任一 open 欠账产生确定性 `fatal_blockers[].code="device_return_debt_open"`。
   - 确认指纹：仅无致命阻塞时签发 `stp-v2-trigger-v1:<sha256>`，输入为规范化编译意图的 canonical JSON（`workflow_version=2`、排序 `v2_steps`、排序 `device_ids`、设备快照含 `host_id`/`lease_generation`/在线态/欠账/租约/排队、`project_id` 与 `log_profile_version`、`specialty_key`、`network_pool_id` 与池配置摘要、脚本版本与摘要、固件摘要、`vbus_slot`、`suite_id`、`timeout_seconds`），确定性可复算且在任一字段变化时漂移；凭据仅以池配置 SHA-256 摘要进入，不出现在明文或快照中。
4. **OpenAPI 与 TS 生成物同 PR 刷新（`backend/main.py`、`contracts/openapi/openapi.json`、`frontend/src/utils/api/generated/schema.d.ts`）**：
   - `backend/main.py` 挂载 `trigger_v2_router`；同 PR 运行 `tools/dev/export_openapi.py --write` 刷新 OpenAPI 3.1 与 `schema.d.ts`（零改 `types.ts`）。

## Alternatives

- **复用 `resource_pool.py::PUBLIC_CONFIG_KEYS` 脱敏网络池**：该白名单包含 `router_ip` / `subnet_cidr` 等内网字段，违反 #4683 B5-3；改为独立收窄字段模型并对自由文本做 IP/CIDR/URL 脱敏。
- **在 preview 内自行实现一套 `v2_steps` 规范化**：会与 U1b `compile_v2_steps` 形成两份契约源，易漂移；改为编译后直接调用 U1b 编译器并追加 canonical 断言，测试中以 `compile_v2_steps(plan_snapshot) == v2_steps` 互证。
- **网络池不自动配对 5A `teardown_network`，仅校验用户是否声明**：会迫使 Agent 了解 ADR-0061 义务细节且允许遗漏解除步骤；改为在 `network_pool_id` 存在且缺少已启用 Stage 5A `teardown_network` 时按活跃最高版本自动补齐，并在确认项中可见。
- **`network_pool_id` 同时写入 `run_context` 与 `plan_snapshot`（沿用 V1 习惯）**：会违反 U1b C1「单一落位」并制造冲突来源；改为仅写 `plan_snapshot` 顶层，`run_context` 只保留 `{"execution_engine": "v2"}`。
- **存在致命阻塞时也签发确认指纹**：会让 `dispatch` 阶段才失败；遵循 Gate-0「仅在无致命阻塞时签发」，有 `fatal_blockers` 时指纹恒为 `null`。

## Verification

- 隔离 PG + 隔离 `nats:2.15.3-alpine -js`（`unset TEST_DATABASE_URL/DATABASE_URL`，经 `scripts/run_pytest.py` 套 cgroup 内存硬顶，使用项目 `.venv` 解释器）：
  - `scripts/run_pytest.py backend/tests/test_trigger_v2_preview.py tests/test_v2_async_auth_dependencies.py tests/test_admin_only_read_surface_register.py -q`：**32 passed**（1 warning）。
  - `backend/tests/test_trigger_v2_preview.py` 覆盖：`STP_V2_*=0` 200 降级 + 503 `V2_TRIGGER_DISABLED` 且零 NATS 连接/查询；catalog/devices/preview 零 `router_ip`/明文密码/内网 IP/`nats://`；`usb_net` 池 422、`skip_disarm` 422、凭据参数 422、缺失固件 object_key/sha256 与无效摘要、VBUS 槽位缺失、MTBF `suite_id` 缺失/停用；稳定性 Stage 2 默认 `sync_device_time@1.0.1` `Asia/Shanghai`；`MAINTENANCE` 租约/open `flash_integrity` 欠账 `device_return_debt_open`；`plan_id` 普通 V1 Plan 派生与系统锚点 422；确认指纹确定性、设备排序无关与 5 类漂移（步骤参数、池配置、项目日志预设版本、设备 `lease_generation`、脚本 `package_sha256`、池切换）；与 U1b `compile_v2_steps` 及 U1a `is_vbus_flash_snapshot` / `resolve_run_offline_policy` 联测互通；隔离 NATS KV 主机能力读取（`kv_available=true`、`host_v2_capable=true`、`vbus_slot_count=4`）。
- 静态、治理与契约门禁：
  - `tools/dev/export_openapi.py --check --require-live --require-ts`：通过（live-backend + ts-codegen；**285 路径 / 610 Schemas** 零漂移）。
  - `scripts/run_gates.py check:quick`：**19 gates 全绿**（含 ruff、eslint、tsc、knip、compileall、lint-imports C1–C5 `5 kept, 0 broken`、inner-imports `602 / 602`、sync-db-ratchet `77 / 77`、openapi-drift）。
  - `tools/dev/check-internal-ip-leak.py --check`：通过（**5121 个文件**无真实内网主机地址）。
  - `tools/dev/check_governance_surface.py --check --base origin/main`：通过（阻塞项 S1–S15、S5x 全绿）。
  - `PYTHONPATH=. lint-imports --no-cache`：C1–C5 **5 kept, 0 broken**；`tools/dev/check_sync_db_ratchet.py`：**77 / 77** 零涨棘轮（V2 同步鉴权引用 0）。

## Revisit

- `POST /api/v2/triggers/dispatch`（U3）需在同一规范化意图与 `_build_fingerprint_document` 口径上复算指纹，并在 PG 锁序内复验设备 `host_id`/`lease_generation`/在线态/欠账、池配置摘要、项目 `log_profile_version` 与脚本 `package_sha256` 漂移后返回 409 `V2_TRIGGER_CONFIRMATION_DRIFT`；若届时分派请求体字段与 preview 请求存在差异，需同步调整本模块的 canonical 文档与测试。
- 现有 `device`/`host` 实时可用性基于 PG 状态 + 可选 KV 能力快照；若后续需要按 `DeviceNetworkSession` 活跃会话细化可用性，可在不改变响应白名单的前提下补充字段。
- `vbus_slot` 目前作为步骤/请求级显式字符串校验，尚未与主机本地槽位映射文件或 KV `vbus_slot_count` 逐槽位核对；真实槽位一致性留待 `15.201` L4 验收与后续专题收口。
