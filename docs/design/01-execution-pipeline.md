# 执行主链路：Plan → PlanRun → Job

> **状态**：Living  
> **关联 ADR**：ADR-0020、ADR-0021、ADR-0022、ADR-0019、ADR-0025  
> **硬契约（状态机 / abort / snapshot / claim）**：见 [`07-execution-protocol.md`](./07-execution-protocol.md)

---

## 1. 端到端流程

```
[用户] Plan 编辑 / 定时 / Plan 链
    ↓
[控制面] POST /plans/{id}/run 或 SCHEDULE/CHAIN 触发
    ↓
[派发] prepare_plan_run — 创 PlanRun(QUEUED) + 目标设备快照（ADR-0026）
    ↓
[准入] admission pump claim → PRECHECK → 慢验证（SSH 可达 / 脚本 sha / 热更新同步）
    ↓ plan_admission_task 单事务物化
[控制面] N×JobInstance(PENDING)
    ↓
[Agent] POST /agent/jobs/claim（版本门禁）→ RUNNING
    ↓
[pipeline_engine] init → patrol(循环) → teardown
    ↓ step_trace / patrol-heartbeat / log_signal
[控制面] 聚合 plan_run_aggregation → PlanRun 终态
    ↓
[后处理] dedup scan/merge、report、JIRA（ADR-0025）
```

---

## 2. Plan 触发方式

| run_type | 触发 | 派发路径 |
|----------|------|----------|
| MANUAL | UI「执行」 | `prepare_plan_run` → PlanRun(QUEUED) → admission |
| SCHEDULE | APScheduler cron | `dispatch_plan`（async）→ `dispatch_plan_sync` → `prepare_plan_run` → QUEUED → admission |
| CHAIN | 上游 PlanRun 终态 | `plan_chain_trigger` → `prepare_plan_run`（子 Run QUEUED）→ admission |

三者统一在 `prepare_plan_run` 收口为 **QUEUED**（不物化 Jobs）；随后由
admission pump（claim QUEUED→PRECHECK，`claim_queued_plan_runs`）与
`plan_admission_task`（单事务物化 Jobs）完成准入（ADR-0026 现行主路径）。

派发失败：PlanRun / Job 显式 FAILED + 审计；支持 `retry-dispatch`（ADR-0021）。
历史 ADR-0021 sync gate（SAQ `precheck_and_dispatch_task`）仅保留在
precheck_reaper 的 V1 兜底与显式重试路径，不在主路径上。

---

## 3. 派发门禁（Precheck / Admission 慢验证）

**服务**：`backend/services/plan_precheck.py`（facade）+ `backend/services/precheck/`；
现行执行者是 admission 的 Phase A（`plan_admission_task`），门禁 phase 语义不变：

| phase | 含义 |
|-------|------|
| verifying | SSH 可达性 |
| syncing | 脚本同步到 Agent 可访问路径 |
| reverifying | 同步后 sha 复核 |
| ready | 可创 Job |
| failed | 阻塞派发 |

状态写入 `PlanRun.run_context.precheck`；SocketIO `precheck_update` 推前端（`DispatchGateCard`）。

---

## 4. Job 生命周期

**状态机**：`backend/services/state_machine.py` + ADR-0003

| 状态 | 说明 |
|------|------|
| PENDING | 已创建，待 Agent claim |
| RUNNING | Agent 执行中 |
| UNKNOWN | 心跳/进程存活待确认；仍持有 lease，非终态 |
| COMPLETED / FAILED / ABORTED | 终态；仅 `/jobs/{id}/complete` 可写入 |

**设备锁**：claim 时创 `device_leases` ACTIVE；续期 `LeaseRenewer`。`RUNNING → UNKNOWN` 时 lease 保留用于设备隔离；仅终态 finalizer 或 UNKNOWN grace 到期释放。Recovery takeover 必须轮换 fencing token。

**中止**：PENDING 可直接 ABORTED；RUNNING 仅记录 `abort_requested` 并要求 Agent 杀掉进程树后通过 `/complete` ACK。ACK 超时先进入 UNKNOWN，不提前释放 lease。

**超时**（`backend/core/job_timeout_config.py`）：

- PENDING 过久 → FAILED  
- RUNNING 心跳丢失 → UNKNOWN → grace → FAILED  
- Patrol 阶段独立心跳窗口（`PATROL_RUNNING_HEARTBEAT_TIMEOUT_SECONDS`）

---

## 5. Pipeline 阶段

```json
{
  "lifecycle": {
    "init": [ { "step_id", "action": "script:...", "version", "params", ... } ],
    "patrol": { "interval_seconds": 60, "steps": [ ... ] },
    "teardown": [ ... ],
    "timeout_seconds": 0
  }
}
```

| 阶段 | 行为 |
|------|------|
| init | 一次性：check_device、monkey_setup 等 |
| patrol | 周期执行 monkey_check；失败退避；manual-retry / manual-exit（ADR-0022） |
| teardown | 终态清理 monkey_teardown |

**Agent**：`pipeline_runner` → `pipeline_engine` → `ScriptRegistry` → subprocess 脚本。

---

## 6. PlanRun 聚合与 Plan 链

**服务**：`aggregator_sync.py` / `plan_run_aggregation.py`

- UNKNOWN 存在时不得聚合终态；全部 Job 终态后计算 SUCCESS / PARTIAL_SUCCESS / FAILED
- lifecycle、watcher_policy、next_plan_id 均以 `PlanRun.plan_snapshot` 为权威；链式触发由 `next_plan_triggered` + 子 Run 唯一约束防重并可补偿
- 仅 SUCCESS / PARTIAL_SUCCESS 默认触发 dedup `scan_task`；FAILED / ABORTED 需人工确认

**查询聚合 API**（PlanRun 详情页）：

| 端点 | 用途 |
|------|------|
| `GET .../chain` | Plan 链 |
| `GET .../timeline` | 三阶段时间线 |
| `GET .../events` | 多源事件流 |
| `GET .../devices` | 设备矩阵 |
| `GET .../watcher-summary` | Watcher 异常聚合 |
| `POST .../abort` | 中止 |

---

## 7. Watcher 与日志（Agent）

Job 执行期间 `JobSession` 绑定 `DeviceLogWatcher`：

1. 检测 AEE / 信号 → `POST /agent/log-signals`  
2. 路径 B 拉取 → **Agent HDD**（方案 C）  
3. 运行日志写 **Agent SSD** `logs/runs/{job_id}/`

控制面：`watcher-summary`、`crash-details`、AnomalyDashboard。

---

## 8. 去重与 JIRA（ADR-0025）

### 8.1 调用模型

- **scan / merge / extract**：绑定 **PlanRun**；由 `RunConsole` 通过 **subprocess** 调用外部工具（Py3.7/3.8 解释器），**非 import** 进后端进程。
- **jira 提单**：与 PlanRun **解耦** → `/api/v1/jira/runs`（运维上传复核后的 xls）。

未配置工具 env 时，去重入口 disabled / 后端 409，不影响主链。

### 8.2 端点

| 环节 | 端点 |
|------|------|
| scan | `POST/GET /api/v1/plan-runs/{id}/dedup/scan`、`.../status` |
| merge | dedup merge API |
| extract | PlanRun 终态确认后 extract |
| jira | `POST/GET /api/v1/jira/runs` |

### 8.3 环境变量（控制面）

**2026-09-13 更新（#788）**：scan 工具键按**角色分离**，权威表见
[`docs/development/environment-variables.md`](../development/environment-variables.md)。

| 变量 | 说明 |
|------|------|
| `STP_BACKEND_DEDUP_SCAN_PYTHON` / `_SCRIPT` | **仅控制面**：merge/scan 工具解释器与 `start_log_scan.py` 路径（`services/dedup_scan.py`）。**#518 起不再回落**旧无前缀键（#295 引入的回落 + WARNING 已删除） |
| ~~`STP_DEDUP_SCAN_PYTHON` / `STP_DEDUP_SCAN_SCRIPT`~~ | 已移除（#3075 收口）：Agent 侧 scan 工具改由 `STP_DEDUP_SCAN_PACKAGE_REF` + `tools_cache` 解析 |
| `STP_DEDUP_SCAN_PACKAGE_REF` | **仅 Agent**：Start-Log-Scan 包引用（唯一配置通道；空/核验失败保持未配置） |
| `STP_JIRA_TOOL_PYTHON` | Jira-Automation 解释器（**2026-09-13 核查：控制面代码中已无读取点**，本行保留待裁） |
| `STP_JIRA_TOOL_DIR` | 厂商 Jira 工具目录（同上，无读取点） |
| `STP_DEDUP_AUTO_SCAN` | 终态自动触发 scan（**2026-09-13 核查：控制面代码中无读取点**；仅见于 `deploy/control-plane/env/*.example` 与热更新下发说明） |

### 8.4 方案 C 演进

scan 输入路径从「15.4 NFS archives」改为 **Agent 本地 HDD**（Sprint 4）；dedup 终态触发条件最终落地为 `should_trigger_dedup(run.status)`（`aggregator.py`），不依赖 `run_log_bundle`；过渡期的 `check_archive_completed` 已废弃删除。见 [`2026-plan-c-storage-and-access.md`](./2026-plan-c-storage-and-access.md) §4.2。

**历史详设（已归档）**：[`archive/migrations/adr-0025-dedup-integration-design-2026-06-16.md`](../archive/migrations/adr-0025-dedup-integration-design-2026-06-16.md)

---

## 9. 关键代码索引

| 步骤 | 文件 |
|------|------|
| 触发 PlanRun | `api/routes/plans.py` |
| Precheck | `services/plan_precheck.py` |
| 分发 Job | `services/plan_dispatcher_sync.py` |
| Agent claim | `api/routes/agent_api.py` |
| 执行 | `agent/pipeline_engine.py` |
| 聚合 | `services/aggregator_sync.py` |
| 前端详情 | `pages/execution/PlanRunDetailPage.tsx` |

---

## 10. 验收

- 主链集成：`backend/tests/integration/test_main_chain_happy_path.py`  
- 平台冒烟：[`acceptance/00-platform-smoke.md`](../acceptance/00-platform-smoke.md)
