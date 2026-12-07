# ADR-0072：稳定性专项统一注册表与测试方案契约校验（`specialty_registry`）

- 状态：**Proposed** v0.1（2026-12-07 起草，待独立复核与 Owner 裁决；归属域 `project-taxonomy`；批次 B16 `#4388`）
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-12-07
- 版本记录：
  - v0.1（2026-12-07）：初稿，基于 `#4388`（批次 B16 Track B Wave 1）、`#4182` 与代码基线 `origin/main@70eb82017` 起草。
- 决策者：待 Owner 裁决；起草：Antigravity（本地工作面）
- 标签：专项注册表, 共享契约, 测试方案, 前置校验
- 归属域：semantic-ownership project-taxonomy
- 关联：
  [ADR-0020](./ADR-0020-plan-step-one-shot-migration.md)（`Plan` / `PlanStep` 显式编排模型）；
  [ADR-0029](./ADR-0029-project-taxonomy-and-param-layering.md)（`specialty` 配套字典表 D6）；
  [ADR-0030](./ADR-0030-multi-case-suite-management.md)（MTBF `TestSuite` 绑定与翻转硬拒）；
  [ADR-0054](./ADR-0054-agent-control-plane-shared-contracts.md)（`backend/agent/contracts/` 共享纯契约包与 C6 纯度约束）；
  [ADR-0058](./ADR-0058-planned-batch-execution.md)（批次交付流程）；
  [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md)（契约写作约定）；
  [ADR-0061](./ADR-0061-device-return-contract.md)（设备归还契约与已接入专项 `disarm` 要求）；
  [ADR-0067](./ADR-0067-project-log-profile-and-param-layering.md)（项目日志预设与 `log_prepare` 前置分层）；
  [ADR-0068](./ADR-0068-specialty-segment-evidence.md)（开关机与 Aging DDR 段级证据）；
  [`docs/design/2026-12-07-domain-and-frontend-ia-redesign.md`](../design/2026-12-07-domain-and-frontend-ia-redesign.md)（领域关系与前端 IA 重构总纲）；
  `#4388`、`#4182`；
  `backend/models/project.py`、`backend/models/plan.py`、`backend/services/plan_run_offline_policy.py`、`backend/agent/contracts/device_return.py`、`backend/agent/contracts/segment_evidence.py`、`backend/api/routes/pipeline.py`、`backend/api/routes/plans.py`、`backend/alembic/versions/j1k2l3m4n5o6_seed_specialty_backfill.py`

---

## 1. 背景与现状实证（基线 `origin/main@70eb82017`）

### 1.1 稳定性专项定义散落 6 处且缺少单一事实源

在现行代码中，「一个稳定性专项应当具备哪些平台语义」分散在 6 个彼此独立的模块与文档中：

| 现行落点 | 当前承载的专项语义 | 结构性问题 |
|---|---|---|
| `backend/models/project.py:93-107`（`specialty` 表） | 仅存 3 列：`key`、`display_name`、`sort_order` | 仅充当下拉枚举，无法承载离线容忍、归还探针、段级证据或标准前置；且 `aging-ddr` 与 `flash` 缺失字典行，长期混入 `ops` |
| `backend/services/plan_run_offline_policy.py:26-34` | 硬编码 `_OFFLINE_EXPECTED_SPECIALTIES = {"power-cycle"}` 与 `_OFFLINE_EXPECTED_SCRIPTS` / `_OFFLINE_EXPECTED_SCRIPT_PREFIXES` | Aging DDR 与刷机被迫靠脚本名启发式兜底，专项键本身无法自解释离线容忍 |
| `backend/agent/contracts/device_return.py` | 维护 ADR-0061 已接入归还契约的专项族集合与解除步骤约定 | 与 `Plan` 编排保存期校验割裂 |
| `backend/agent/contracts/segment_evidence.py:60` | 维护开关机与 Aging DDR 段级证据覆盖表 | 专项键常量与字典表未做统一校验 |
| `backend/api/routes/pipeline.py:27` | 维护模板专项键集合与模板路由 | 前端新建/编辑 `Plan` 无法按专项查询契约摘要与标准前置清单 |
| `.agents/skills/stability-plan-launch/SKILL.md` | 以人工 SOP 规定稳定性专项 `init` 阶段必须包含 `sync_device_time` 与 `log_prepare` | 仅靠人工或 AI 记忆执行，平台保存与编辑页无实时自检与一键补齐 |

### 1.2 演进动因与约束边界

1. 批次 B16（`#4388`）拟将前端「测试方案（`Plan`）」页升级为以稳定性专项为一级切换轴、自动展示专项契约摘要与「标准前置步骤 / 专项核心步骤」分层编辑的视图，并在「项目管理（`TestProject`）」详情页渲染 `Build × 专项` 覆盖矩阵；
2. 既有的 `AGENTS.md` 硬不变量与 ADR-0020 要求：`Plan` 不存 `lifecycle` JSON，步骤必须以显式 `PlanStep` 行表达，不得在派发时隐式注入未落库的公共步骤；
3. ADR-0054 要求：Agent 与控制面共享的定义必须归口 `backend/agent/contracts/` 且保持 C6 纯度（仅标准库与已登记可选依赖，无 ORM 与 import 期副作用）。

---

## 2. 决策

> 以下 D1–D5 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 单一共享专项注册表 `backend/agent/contracts/specialty_registry.py`（ADR-0054）

1. 实施者必须在 `backend/agent/contracts/specialty_registry.py` 建立稳定性专项的单一静态不可变注册表（`SPECIALTY_REGISTRY: Mapping[str, SpecialtySpec]`），涵盖以下 8 个规范专项键：`monkey`、`mtbf`、`power-cycle`、`sleep`、`gpu`、`aging-ddr`、`flash`、`ops`。
2. 实施者必须通过幂等 Alembic 种子迁移在 `specialty` 表补齐 `aging-ddr`（显示名「Aging DDR」）与 `flash`（显示名「刷机」）两行，确保数据库 `specialty` 字典键集合与 `SPECIALTY_REGISTRY` 键集合完全一致；任何新增或调整规范专项的 PR 必须由单元测试双向校验 `specialty` 迁移种子与 `SPECIALTY_REGISTRY` 零漂移。
3. 每条 `SpecialtySpec`（frozen dataclass）必须显式声明以下只读契约字段：
   - `key`（规范专项键）、`display_name`（中性中文显示名）、`sort_order`（展示序）；
   - `offline_expected: bool`（该专项执行期间设备 ADB 离线是否属于预期正常过程：`power-cycle`、`aging-ddr`、`flash` 为 `True`，其余为 `False`）；
   - `default_abnormal_offline_seconds: int`（`offline_expected=False` 时的默认异常离线阈值，默认 `1800`）；
   - `return_onboarded: bool`（是否已接入 ADR-0061 归还契约；与 `device_return.py` 同源引用，不得双写）；
   - `segment_evidence_supported: bool`（是否支持 ADR-0068 段级有效执行量投影）；
   - `requires_suite: bool`（是否强制绑定 ADR-0030 `TestSuite`；`mtbf` 为 `True`，其余为 `False`）；
   - `requires_standard_presteps: bool`（是否纳入稳定性专项标准公共前置软检查；`monkey`、`mtbf`、`power-cycle`、`sleep`、`gpu`、`aging-ddr` 为 `True`，`flash`、`ops` 为 `False`）；
   - `default_template: Optional[str]`（关联 `backend/schemas/pipeline_templates/*.json` 的默认模板名，供新建方案与一键同步前置参照）；
   - `standard_presteps: tuple[StandardPrestepSpec, ...]`（标准公共前置步骤序列，定义 `stage="init"`、`script_name` 与推荐最低版本基准，如 `check_device`、`sync_device_time`、`log_prepare`）。
4. `backend/agent/contracts/specialty_registry.py` 必须严格遵守 ADR-0054 D2 与 C6 纯度约束：仅可以依赖 Python 标准库及同目录 `backend/agent/contracts/*` 契约模块，不得导入 SQLAlchemy、`backend.models`、`backend.services` 或执行磁盘/网络 I/O。

### D2 既有散落判定的统一收口

1. 实施者必须将以下既有消费方改写为读取 `specialty_registry.py`，不得在消费方模块内继续维护独立的专项键硬编码集合：
   - `backend/services/plan_run_offline_policy.py`：由 `SPECIALTY_REGISTRY` 读取 `offline_expected` 与 `default_abnormal_offline_seconds`（同时保留对存量 `specialty_key` 为空或旧 `ops` 历史快照按脚本名回退的向后兼容）；
   - `backend/agent/contracts/device_return.py` 与 `backend/agent/contracts/segment_evidence.py`：专项键常量与元属性必须与 `specialty_registry.py` 双向对齐并由单测守卫；
   - `backend/api/routes/pipeline.py`：模板归属专项校验改读 `SPECIALTY_REGISTRY`；
   - `backend/api/routes/plans.py`（`GET /api/v1/specialties`）：在读取 `specialty` 表的基础上合入 `SPECIALTY_REGISTRY` 只读契约元数据对外暴露。

### D3 测试方案（`Plan`）分级契约校验与显式前置一键补齐

1. 控制面在 `Plan` 创建、更新（`POST/PUT /api/v1/plans`）与派发校验路径中，必须按以下两级强度执行专项契约校验，不得混淆硬约束与软提示：
   - **硬拒绝（HTTP 422 / `PlanDispatchError`）**：仅限安全与正确性不变量，包括：
     1. `spec.requires_suite == True`（如 `mtbf`）但 `Plan` 未绑定有效 `TestSuite`（承接 ADR-0030 v1.8 硬拒规则）；
     2. `spec.return_onboarded == True`（已接入 ADR-0061 的专项）但 `Plan` 缺失对应专项解除（`disarm`）收尾步骤（承接 ADR-0061 归还不变量）。
   - **软警告（响应附带 `contract_warnings` 列表，不阻断保存或存量派发）**：仅限标准运行实践规范，包括：
     1. `spec.requires_standard_presteps == True` 时缺失 `sync_device_time` 或 `log_prepare` 等标准公共前置步骤；
     2. 已有标准公共前置步骤的 `script_version` 低于 `standard_presteps` 声明的推荐基准版本（如低于 `log_prepare@1.2.0`）。
2. 所有标准公共前置步骤必须继续以显式 `PlanStep` 行持久化在 `plan_step` 表中（遵守 ADR-0020 透明性）；控制面与 Agent 均不得在派发或执行期隐式注入未落库于 `plan_step` 的公共步骤。
3. 控制面必须提供幂等的显式前置合成接口（`POST /api/v1/plans/{plan_id}/sync-standard-presteps` 或同等草稿合成接口），按目标专项的 `standard_presteps` 补齐缺失的标准前置步骤或将过期标准前置步骤版本升级至控制面当前活跃推荐版本（保留用户已配置的非冲突 `PlanStep.params` 与全部专项核心步骤不变），并记录标准操作审计日志。

### D4 只读元数据接口与前端分层渲染约定

1. `GET /api/v1/specialties` 必须保持向后兼容（保留 `id`、`key`、`display_name`、`sort_order` 既有字段），并附加 `contract` 只读块（含 D1.3 全部契约字段与控制面当前活跃推荐前置版本解析结果）。
2. 前端「测试方案（`PlanEditPage`）」实施者必须仅依据 `GET /api/v1/specialties` 返回的 `standard_presteps` 集合将显式 `PlanStep` 列表视觉分组为「标准前置步骤（默认紧凑折叠，可一键展开逐项编辑）」与「专项核心步骤」，不得在前端硬编码第二套专项前置清单。

### D5 明确不做与复议触发条件

1. **明确不做**：
   - 本 ADR 不提供运行时在线增删改 `specialty` 或动态改写专项契约的写 API（专项增减仍经代码 PR + Alembic 迁移发布，确保与脚本/探针/模板同版本受控）；
   - 本 ADR 不自动改写存量历史 `Plan` 的 `PlanStep` 行或强制阻断未升级存量 `Plan` 的执行；
   - 本 ADR 不修改 `PlanStep` 数据表结构，也不引入新 `Campaign` 实体表。
2. **复议触发条件**：
   - 若多站点（ADR-0041）出现不同站点需要独立启用不同专项归还契约或差异化前置标准 → 规划者可以复议按站点配置覆盖层，但不得破坏控制面与 Agent 共享契约的确定性；
   - 若未来出现需要由非研发人员自助注册全新测试专项的产品需求 → 规划者可以另立 ADR 评估元数据驱动专项扩展边界。

---

## 3. 备选方案与权衡

| 方案 | 做法 | 不选的原因 |
|---|---|---|
| 方案 A（全量迁移入 `specialty` DB JSONB 列） | 把离线容忍、归还标志、前置规则写入数据库表并提供管理写接口 | Agent 侧无法直接读取 DB 表（破坏 ADR-0054 共享契约）；运行期可被误改导致与已发布脚本/探针版本失配 |
| 方案 B（派发期隐式自动注入公共前置） | `PlanStep` 不存 `check_device` / `sync_device_time` / `log_prepare`，由 dispatcher 派发时动态拼入 | 破坏 ADR-0020 显式编排透明性；用户在编辑器看不到真实执行步骤与参数（破坏 ADR-0060 L1 投影） |
| 方案 C（标准前置缺失一律硬拒绝） | 缺失 `sync_device_time` 或旧版 `log_prepare` 直接 422 阻断保存与派发 | 阻断特殊排障场景与历史存量方案微调，误伤运营灵活性 |
| **选定方案（D1–D4）** | `backend/agent/contracts/specialty_registry.py` 静态单一事实源 + `specialty` 迁移对齐 + 硬/软分级校验 + 显式 `PlanStep` 一键补齐 | 零双标漂移、满足 ADR-0054 C6 纯度、守住 ADR-0020/0060 透明性，同时为前端「测试方案」分层编辑与项目矩阵提供唯一真源 |

---

## 4. 影响面与风险控制

- **数据库**：仅 1 份幂等向前迁移，向 `specialty` 表补插 `aging-ddr` 与 `flash` 两行（`ON CONFLICT (key) DO NOTHING`），无表结构破坏与锁表风险；不改写存量 `plan.specialty_id`（存量归类到 `ops` 的 Aging DDR / 刷机方案由运营按需调整或显式迁移，避免静默改变既有报表口径）。
- **控制面与 Agent**：`specialty_registry.py` 位于 `backend/agent/contracts/`，随正常 `agent-code` 发布（ADR-0054），无新发布单元、无新 env 键。
- **兼容性**：`plan_run_offline_policy.py` 对存量无 `specialty_key` 或仍标 `ops` 的历史快照保留脚本名回退分支，确保已运行的 7D 长稳任务零回归。

---

## 5. 落地规划与边界反例（承接批次 B16 `#4388` W1-U2）

本 ADR 经独立复核通过并由 Owner 裁决转 `Accepted` 后，按批次 B16（`#4388`）**W1-U2** 单元落地，必须覆盖以下边界反例测试：

1. **C6 纯度守卫**：AST 静态测试证实 `backend/agent/contracts/specialty_registry.py` 零 ORM/服务/网络导入；
2. **DB 种子与注册表双向等价**：空库执行 `alembic upgrade head` 后，`specialty` 表全量 `key` 集合精确等于 `set(SPECIALTY_REGISTRY.keys())`；
3. **离线策略兼容回归**：`power-cycle` / `aging-ddr` / `flash` 返回 `offline_expected=True`；`monkey` / `mtbf` / `sleep` / `gpu` 返回 `offline_expected=False, threshold=1800`；存量 `specialty_key="ops"` 且含 `aging_ddr_setup` 的历史快照仍回退识别为 `offline_expected=True`；
4. **分级校验反例**：
   - `mtbf` 未绑定 `TestSuite` → 422 硬拒绝；
   - 已接入 ADR-0061 专项（`power-cycle`）缺失对应 `disarm` 步骤 → 422 硬拒绝；
   - `sleep` 缺失 `sync_device_time` → 保存成功并返回 `contract_warnings`（code=`missing_standard_prestep`）；
5. **一键补齐幂等性**：对缺失 `sync_device_time` 且 `log_prepare@1.0.0` 的 `sleep` 方案调用 `POST /api/v1/plans/{id}/sync-standard-presteps` → 按序补齐 `sync_device_time`、升级 `log_prepare` 至活跃推荐版本、保留原步骤自定义参数与专项核心步骤；重复调用第二次为幂等无变化；
6. **`GET /api/v1/specialties` 契约完整性**：返回 8 个专项且每项均含既有 4 列与完整 `contract` 只读块。

---

## 6. 关联实现与文档

- 批次载体：[#4388](https://github.com/DUElost/stability-test-platform/issues/4388)（B16 Track B Wave 1）、[#4182](https://github.com/DUElost/stability-test-platform/issues/4182)
- 领域与前端 IA 重构总纲：[`docs/design/2026-12-07-domain-and-frontend-ia-redesign.md`](../design/2026-12-07-domain-and-frontend-ia-redesign.md)
- 转 `Accepted` 时同步传播清单：
  1. [`docs/design/2026-semantic-ownership.md`](../design/2026-semantic-ownership.md)：在 `project-taxonomy` 行补齐本 ADR `## 2. 决策` 实锚（或独立拆行 `specialty-contract` 并更新本 ADR 头部 `归属域`，遵循 S15⑤）；
  2. [`docs/adr/README.md`](./README.md)：将本 ADR 状态翻转为 `Accepted` v1.0 并更新 M7 看板。
