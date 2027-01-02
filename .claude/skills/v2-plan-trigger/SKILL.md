---
name: v2-plan-trigger
description: "通过控制面 /api/v2/triggers API（catalog、devices、preview、dispatch）安全触发原生六阶段 V2 PlanRun（专项任务）的标准 SOP，配套零第三方依赖标准库脚本 scripts/v2_trigger.py。触发时机：外部 Agent 或操作员在无前端表单场景下查询可用项目/专项/活跃脚本/活跃 wifi 网络池/设备可用性、执行零副作用干跑预览与一屏人工确认、凭不可变 confirmation_fingerprint 原子派发 V2 专项任务，或处置 V2_TRIGGER_CONFIRMATION_DRIFT 409 漂移与 V2_TRIGGER_DISABLED 503 关停。"
---

# V2 原生六阶段无前端触发 SOP（v2-plan-trigger）

适用条件：外部 Agent 或操作员在不依赖前端建单表单的情况下，通过控制面 `/api/v2/triggers/*` 端点与配套脚本 `.claude/skills/v2-plan-trigger/scripts/v2_trigger.py` 触发原生六阶段 V2 `PlanRun`（专项任务）。

> 警告：`POST /api/v2/triggers/dispatch` 是不可逆的状态变更动作。执行者不得跳过 `preview` 干跑预览与操作员一屏人工确认，不得隐式重试任何失败或 HTTP 409 漂移的 `dispatch` 请求；违反流程会误派发真机作业、占用设备租约或放大并发冲突。

> 警告：执行者不得在命令行参数、JSON 请求文件、聊天输出或日志中写入或打印明文密码、Bearer token、`refresh_token` 或任何私钥凭据。所有地址示例统一使用 `https://stp.example.invalid`（或 RFC 5737 示例地址 `198.51.100.10`），设备串号示例统一使用 `dev-demo-01` 或 `<device_serial>`。

## 一、环境与鉴权前置

Agent 必须通过环境变量提供控制面地址与鉴权材料。脚本调用 `POST /api/v1/auth/token` 时使用 `application/x-www-form-urlencoded` 表单体解析裸 `TokenOut` JSON，后续请求 `/api/v2/triggers/*` 仅携带 `Authorization: Bearer <access_token>`（不携带 Cookie，不触发 CSRF 校验）。

| 环境变量 | 说明 |
|---|---|
| `STP_BASE_URL` | 控制面基地址，例如 `https://stp.example.invalid`（脚本只接受 `http://` 或 `https://`，且不得内嵌 `user:pass@`） |
| `STP_BEARER_TOKEN` | 可选；操作员已有有效 Bearer token 时直接设置，脚本将跳过 `/api/v1/auth/token` |
| `STP_USERNAME` | 未提供 `STP_BEARER_TOKEN` 时用于换取 token 的用户名 |
| `STP_PASSWORD` | 未提供 `STP_BEARER_TOKEN` 时用于换取 token 的密码（仅经环境变量读取） |
| `STP_TIMEOUT_SECONDS` | 可选；单次 HTTP 请求超时秒数（默认 `30`） |

调用内网控制面实例时，执行者必须清理 `HTTP_PROXY` 与 `HTTPS_PROXY`，或将目标主机加入 `NO_PROXY`，避免请求经代理转发失败。

按顺序执行以下步骤：

1. 检查当前环境中是否已导出 `STP_BASE_URL`，以及 `STP_BEARER_TOKEN` 或 `STP_USERNAME` + `STP_PASSWORD`（仅检查变量是否非空，例如 `test -n "$STP_BASE_URL"`，不打印变量值）。
   预期：变量非空且未把明文凭据写入命令行参数或文件。
2. 如果上述环境变量缺失，停止本流程，并提示操作员先在安全环境中导出对应变量。
3. 确认本机具备 Python 3.10 及以上解释器（`python3 --version`）；`scripts/v2_trigger.py` 仅使用 Python 标准库，不依赖仓库虚拟环境或第三方包。
   预期：输出 `Python 3.10` 或更高版本。

## 二、发现目录与候选设备

> 警告：执行者不得在控制面返回 `v2_enabled=false` 时继续调用 `preview` 或 `dispatch`。继续推进会触发 HTTP 503 `V2_TRIGGER_DISABLED`，并误导操作员以为当前实例已开启 V2 准入。

按顺序执行以下步骤：

1. 运行目录发现命令（`GET /api/v2/triggers/catalog`）：
   `python3 .claude/skills/v2-plan-trigger/scripts/v2_trigger.py catalog`
   预期：返回脱敏 JSON，包含 `v2_enabled`、`projects`、`specialties`、`scripts`、`network_pools`、`mtbf_suites` 与 `builtin_actions`。
2. 如果 `catalog` 返回 `v2_enabled` 为 `false`，停止本流程，告知操作员当前控制面实例未开启 V2（未同时开启 `STP_V2_ADMISSION_ENABLED` 与 `STP_V2_NATS_ENABLED`）。
3. 运行候选设备查询命令（`GET /api/v2/triggers/devices`，多值过滤使用重复查询参数且不含 `[]`）：
   `python3 .claude/skills/v2-plan-trigger/scripts/v2_trigger.py devices --platform <platform> --limit 100`
   也可以按 `--device-ids <id1,id2>` 或 `--serials <dev-demo-01,dev-demo-02>` 收窄候选范围。
   预期：返回脱敏 JSON，包含 `v2_enabled`、`kv_available`、`total` 与 `devices`（含 `host_v2_capable`、`availability`、`blocking_reasons`、`device_return_debt_open`、`maintenance_lease` 与 `queued_plan_runs`）。
4. 如果 `devices` 返回 `v2_enabled` 为 `false`，停止本流程，告知操作员当前控制面实例未开启 V2。
5. 如果候选设备中存在 `host_v2_capable=false`、`device_return_debt_open=true`、`maintenance_lease=true` 或其他 `blocking_reasons`，向操作员逐台列出阻断原因，并在进入 `preview` 前确认目标设备池。

## 三、高危参数与默认值硬门禁

以下规则适用于构建 `preview` 与 `dispatch` 的 JSON 请求体：

- 操作员必须显式提供刷机场景下的 `firmware_object_key`、64 位十六进制 `firmware_manifest_sha256` 与 `vbus_slot`；Agent 不得静默推断、补全或复用历史值。
- 操作员必须显式提供活跃 `wifi` 网络池的顶层字段 `network_pool_id`；Agent 不得静默推断，也不得将 `network_pool_id` 或 `wifi_pool_id` 写入步骤 `params`。当前 V2 触发不支持 `usb_net` 池（控制面返回 HTTP 422 `V2_TRIGGER_USBNET_POOL_UNSUPPORTED`）。
- 操作员必须显式提供 MTBF 专项的 `suite_id`；Agent 不得静默推断。
- Agent 不得在顶层请求体或任何步骤 `params` 中设置 `skip_disarm`（Stage 5A 解除义务强制保留，任意非空取值返回 HTTP 422 `SKIP_DISARM_FORBIDDEN`）。
- Agent 不得在任何步骤 `params` 中携带凭据键（`password`、`passwd`、`pwd`、`secret`、`token`、`credential`、`api_key`、`private_key`）或嵌套 `params_json`（任意大小写均返回 HTTP 422 `PARAMS_JSON_FORBIDDEN`）。
- 稳定性专项在 Stage 2（`WORKFLOW_STAGE_PRE_TEST`）默认注入 `sync_device_time@1.0.1`（`params: {"timezone": "Asia/Shanghai"}`）；Agent 不得删除或绕过该校时前置步骤。
- `mode="declarative"` 的 `v2_steps` 约定：`action` 使用裸 `<kind>:<name>`（不内嵌 `@version`），版本独立写在 `action_version` 字段；`mode="plan_id"` 不得传入 `steps`，也不得引用系统锚点 `Plan`。

示例声明式请求体（占位值仅作格式参考，执行者必须替换为真实用户确认值）：

```json
{
  "mode": "declarative",
  "specialty_key": "monkey",
  "project_id": 1,
  "serials": ["dev-demo-01"],
  "steps": [
    {
      "stage": "WORKFLOW_STAGE_PRE_TEST",
      "action": "script:sync_device_time",
      "action_version": "1.0.1",
      "params": {"timezone": "Asia/Shanghai"}
    }
  ]
}
```

上述示例未启用网络池。如果操作员启用活跃 `wifi` 网络池并传入顶层 `network_pool_id`，Agent 必须在 `steps` 中同步配置启用的网络消费步骤（例如 `script:setup_network`、`script:connect_wifi` 或 `script:monkey_setup`），否则控制面返回 HTTP 422 `NETWORK_POOL_REQUIRES_NETWORK_STEP`。

如果步骤包含 `setup_network` 或 `teardown_network`，操作员必须确保目标主机的 `STP_PYTHON_BIN` 具备 Agent Python 依赖（例如 `pydantic`）。

### Stage 4C 自定义脚本并行挂接规范与声明式范例

适用条件：操作员在同一 `mode="declarative"` 请求中并行挂接 Stage 4C 自定义脚本循环（阶段名 `WORKFLOW_STAGE_LOOP_4C_CUSTOM`）时使用本范例，例如卡态自愈、内存泄漏监测与 SurfaceFlinger 图层泄漏监测。

以下各条均为要求：

- Agent 必须在每个 4C 步骤中显式声明 `action_version`（三项业务脚本当前均为 `"1.0.0"`）；缺版本返回 HTTP 422 `SCRIPT_VERSION_REQUIRED`，且 4C 步骤不适用其他阶段的默认版本回退。
- Agent 必须为每个 4C 步骤设置 `non_fatal: true`（省略时控制面按 `true` 规范化）；显式传 `false` 返回 HTTP 422 `CUSTOM_4C_MUST_BE_NON_FATAL`。
- Agent 必须把每个 4C 步骤的 `interval_seconds` 控制在 `10..86400`（省略按 `60`），并把 `timeout_seconds` 控制在 `5..1800`（省略按 `120`）；越界返回 HTTP 422 `INVALID_CUSTOM_4C_INTERVAL` / `INVALID_CUSTOM_4C_TIMEOUT`。
- Agent 不得在同一请求中挂接超过 8 个 4C 步骤（超过返回 HTTP 422 `CUSTOM_4C_STEP_LIMIT_EXCEEDED`）。
- Agent 不得在 4C 步骤 `params` 中写入凭据键或嵌套 `params_json`（沿用第三节门禁，任意大小写返回 HTTP 422 `PARAMS_JSON_FORBIDDEN`）。
- Agent 必须在第四节一屏人工确认中一并呈现 `preview` 返回的 `code="custom_4c"` 摘要项（步骤数、脚本@版本、间隔与超时）。
- 建议操作员在 `custom_memleak_monitor` 的 hprof 抓取链上设置 `timeout_seconds: 600`；`custom_freeze_recovery` 与 `custom_layer_leak_monitor` 可以使用默认 `120`。

三项业务脚本 `1.0.0` 的关键参数（均可省略，省略取默认值）：

| 脚本 | 关键参数（默认值） |
|---|---|
| `custom_freeze_recovery` | `confirm_count=3`（1..20）、`cooldown_seconds=300`、`allow_root_fallback=false`、`target_package="com.android.systemui"` |
| `custom_memleak_monitor` | `tier1_pct=85`、`tier2_pct=95`、`reset_pct=35`、`app_cooldown_seconds=1800`、`ss_early_cooldown_seconds=600`、`ss_rss_cooldown_seconds=7200` |
| `custom_layer_leak_monitor` | `layer_threshold=3500`、`cooldown_seconds=300`、`layer_growth_delta=200` |

> 警告：下面示例仅示范 `step_id` 与参数键位。Agent 不得把示例中的参数当作所有专项的统一取值；派发前操作员必须在 `preview` 一屏确认中核对 `custom_4c` 摘要项、目标设备与 `confirmation_fingerprint`。

声明式并行挂接示例（`mode="declarative"`，含三个 4C 步骤）：

```json
{
  "mode": "declarative",
  "specialty_key": "monkey",
  "project_id": 1,
  "serials": ["dev-demo-01"],
  "steps": [
    {
      "step_id": "c4c-freeze",
      "stage": "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
      "action": "script:custom_freeze_recovery",
      "action_version": "1.0.0",
      "non_fatal": true,
      "interval_seconds": 20,
      "timeout_seconds": 120,
      "params": {
        "confirm_count": 2,
        "cooldown_seconds": 300,
        "allow_root_fallback": false
      }
    },
    {
      "step_id": "c4c-memleak",
      "stage": "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
      "action": "script:custom_memleak_monitor",
      "action_version": "1.0.0",
      "non_fatal": true,
      "interval_seconds": 30,
      "timeout_seconds": 600,
      "params": {
        "tier1_pct": 85,
        "tier2_pct": 95,
        "reset_pct": 35,
        "app_cooldown_seconds": 1800
      }
    },
    {
      "step_id": "c4c-layers",
      "stage": "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
      "action": "script:custom_layer_leak_monitor",
      "action_version": "1.0.0",
      "non_fatal": true,
      "interval_seconds": 20,
      "timeout_seconds": 120,
      "params": {
        "layer_threshold": 3500,
        "cooldown_seconds": 300,
        "layer_growth_delta": 200
      }
    }
  ]
}
```

上述示例未启用网络池。如果操作员同时启用活跃 `wifi` 网络池并传入顶层 `network_pool_id`，仍按本节前述规则同步配置网络消费步骤。

## 四、干跑预览与一屏人工确认

按顺序执行以下步骤：

1. 将已校验的 JSON 请求体保存为临时文件（例如 `preview-request.json`）或通过标准输入传给 `preview` 子命令：
   `python3 .claude/skills/v2-plan-trigger/scripts/v2_trigger.py preview --payload preview-request.json`
   预期：脚本返回退出码 `0` 与脱敏 `TriggerV2PreviewOut` JSON（零数据库写入、零 NATS 发布），含 `v2_steps`、`resolved_devices`、`excluded_devices`、`host_readiness`、`fatal_blockers`、`queueable_blockers`、`warnings`、`confirmation_items` 与不可变 `confirmation_fingerprint`。
2. 如果 `preview` 返回退出码 `4`（HTTP 503 `V2_TRIGGER_DISABLED`），停止本流程，告知操作员当前控制面实例未开启 V2。
3. 如果 `preview` 返回其他非零退出码（例如 HTTP 422 参数门禁失败），停止本流程，按 stderr 中的结构化 `code` 与 `message` 向操作员报告原因，修正输入后重新执行第 1 步。
4. 向操作员一屏完整呈现以下核对项：
   - 专项与项目（`specialty_key`、`project_id`、`network_pool_id`、`suite_id`、固件对象与校验和、`vbus_slot`、`timeout_seconds`）；
   - `confirmation_items` 全量条目（含 `severity`、`title`、`detail`）；
   - 目标设备（`resolved_devices`、`excluded_devices`）与 `host_readiness`；
   - `fatal_blockers`、`queueable_blockers` 与 `warnings`；
   - 不可变 `confirmation_fingerprint`（`stp-v2-trigger-v1:<64hex>`）。
5. 如果 `fatal_blockers` 非空或 `confirmation_fingerprint` 为空，停止本流程，向操作员列出全部阻断项并不得进入 `dispatch`。
6. 如果 `queueable_blockers` 非空，明确提示操作员目标设备存在排队/忙碌状态，并在调用 `dispatch` 前要求操作员单独确认是否继续尝试。
7. 等待操作员对第 4 步一屏摘要与 `confirmation_fingerprint` 给出明确人工确认。
   预期：操作员明确回复同意按该指纹派发；未获得明确确认前，Agent 不得执行第五节。

## 五、原子派发与 409 漂移硬中止

> 警告：下一步调用 `POST /api/v2/triggers/dispatch`，会在控制面事务内创建 `PlanRun`（状态 `QUEUED`）、绑定目标设备并记录审计事件。执行者必须携带来自第四节 `preview` 的不可变 `confirmation_fingerprint`，且仅在操作员明确确认后执行一次。遇到 HTTP 409 `V2_TRIGGER_CONFIRMATION_DRIFT`、`V2_TRIGGER_IDEMPOTENCY_CONFLICT`、设备忙碌/排队拒单或 HTTP 503 `V2_TRIGGER_DISABLED` 时，执行者必须立即中止并提示重新 `preview` 与二次确认，不得隐式重试 `dispatch` 或自动重调 `preview`——隐式重试会绕过人工确认并可能引发重复派发或掩盖并发状态漂移。

按顺序执行以下步骤：

1. 调用 `dispatch` 子命令，显式传入 `--fingerprint <confirmation_fingerprint>`，并建议传入唯一 `--idempotency-key <key>`（按用户作用域隔离，24 小时有界判重窗）：
   `python3 .claude/skills/v2-plan-trigger/scripts/v2_trigger.py dispatch --payload preview-request.json --fingerprint <confirmation_fingerprint> --idempotency-key <idempotency_key>`
   预期：脚本返回退出码 `0` 与脱敏 `TriggerDispatchOut` JSON，含 `plan_run_id`、`root_plan_run_id`、`status`、`idempotent_replay`、`monitor_url` 与 `delivery_url`。
2. 如果脚本返回退出码 `2`（缺少或冲突的 `confirmation_fingerprint`），确认脚本未发出任何 HTTP 请求，补齐与人工确认一致的指纹后重新核对。
3. 如果脚本返回退出码 `3`（HTTP 409，如 `V2_TRIGGER_CONFIRMATION_DRIFT` 或 `V2_TRIGGER_IDEMPOTENCY_CONFLICT`，或并发锁内检测到设备忙碌/排队拒单），立即停止本流程，向操作员报告 stderr 中的 `code` 与 `message`：
   - 如果为 `V2_TRIGGER_CONFIRMATION_DRIFT`（含锁内设备忙碌/排队/租约变化引发的 409），说明状态已漂移，提示操作员回到第四节重新执行 `preview` 并完成二次人工确认后再决定是否重派；
   - 如果为 `V2_TRIGGER_IDEMPOTENCY_CONFLICT`，说明同一 `idempotency_key` 曾绑定不同指纹，提示操作员重新 `preview`、完成二次确认并更换新的 `--idempotency-key`；
   - 执行者不得自动重试 `dispatch`，也不得自动重新调用 `preview`。
4. 如果脚本返回退出码 `4`（HTTP 503 `V2_TRIGGER_DISABLED`）或其他非零退出码，立即停止本流程，原样向操作员报告脱敏后的结构化错误并等待指示。

## 六、交回前端高频观测

按顺序执行以下步骤：

1. 从 `dispatch` 成功的 JSON 输出提取 `plan_run_id`、`status`、`idempotent_replay`、`monitor_url` 与 `delivery_url`。
   预期：`plan_run_id` 为正整数，`monitor_url` 与 `delivery_url` 指向既有 V2-S4 前端页面（如 `/execution/plan-runs/<plan_run_id>?section=monitoring` 与 `?section=delivery`）。
2. 将 `plan_run_id`、完整监控页地址（`<STP_BASE_URL><monitor_url>`）与完整交付页地址（`<STP_BASE_URL><delivery_url>`）交回操作员，由操作员在既有 V2-S4 页面跟踪实时状态、日志收敛与收取结果。
   预期：操作员获得可直接打开的监控页与交付页链接，Agent 不再轮询替代前端高频观测。
