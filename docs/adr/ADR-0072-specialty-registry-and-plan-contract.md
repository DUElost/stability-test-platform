# ADR-0072：稳定性专项分类注册表与测试方案软契约校验（`specialty_registry`）

- 状态：**Accepted** v1.0（2026-12-07 经 PR #4389 第 2 轮权威独立复核（`83308b549`）与 R1 增量闭合（`89e579c3a`）通过，Owner 同日裁决接受全文；归属域 `project-taxonomy`；按批次 B16 `#4388` W1-U2 实施）
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-12-07
- 版本记录：
  - v1.0（2026-12-07）：PR `#4389` 第 2 轮权威独立复核（`issuecomment-7476522762`）与 R1 增量核对（`issuecomment-7477250804`）全部闭合，Owner 同日裁决转 `Accepted`（`#4388`）；同步完成 §6 传播清单（`docs/design/2026-semantic-ownership.md` 在 `project-taxonomy` 行补齐本 ADR 实锚、`docs/adr/README.md` 主表与 M7 看板翻为 `Accepted` v1.0）。
  - v0.2（2026-12-07）：按 PR `#4389` 第 1 轮权威复核（`issuecomment-7475370113`）全面收口 U2a / U2b / N1 / N2 与 ADR-0059 规则句：① 明确「专项分类标签」与「执行安全足迹」解耦——ADR-0030 v1.8（按启用 `mtbf_*` 脚本硬拒无套件）、ADR-0061（`validate_onboarded_teardown_shape` 按启用 init 足迹硬拒缺 `disarm` 并保留 `powercycle_adb` 无 APK 足迹与 `usb_net` 既有例外）及 ADR-0068（按 setup/finish 动作判段级覆盖）继续保持唯一安全与覆盖权威，本 ADR 不以专项标签触发安全硬拒；② 补齐 `pipeline.py`、`aging_ddr`/`flash_unisoc`/`flash_unisoc_bsl` 模板 JSON、`script_tags.py` 消费方对齐，`plan_run_offline_policy.py` 保留任意标签下的脚本回退（如 `monkey + flash_firmware`）与巡检 `max_offline_seconds`（含 `0`）覆写，并在 `build_plan_snapshot` 冻结 `plan["specialty_key"]`；③ 修正 `/api/v1/specialties` 既有出参为 3 字段（`key`、`display_name`、`sort_order`，不含 `id`）；④ 将前置一键补齐收敛为纯无状态草稿合成接口 `POST /api/v1/plans/sync-standard-presteps-draft`（零 DB 写入，落库复用既有 `PUT /api/v1/plans/{id}` 的鉴权、锁与乐观并发），明确尊重 `clean_env` 顺序且排除 `flash`/`ops`；⑤ 同步基线至 `origin/main@a40f9684c` 并消除第 6 节重复标题串。
  - v0.1（2026-12-07）：初稿，基于 `#4388`、`#4182` 与基线 `origin/main@70eb82017` 起草。
- 决策者：Owner（2026-12-07 裁决接受）；起草：Antigravity（本地工作面）
- 标签：专项注册表, 共享契约, 测试方案, 前置校验
- 归属域：semantic-ownership project-taxonomy
- 关联：
  [ADR-0020](./ADR-0020-plan-step-one-shot-migration.md)（`Plan` / `PlanStep` 显式编排模型）；
  [ADR-0029](./ADR-0029-project-taxonomy-and-param-layering.md)（`specialty` 配套字典表 D6）；
  [ADR-0030](./ADR-0030-multi-case-suite-management.md)（MTBF 套件绑定——按启用的 `mtbf_*` 脚本判定，本 ADR 不改其判据）；
  [ADR-0054](./ADR-0054-agent-control-plane-shared-contracts.md)（`backend/agent/contracts/` 共享纯契约包与 C6 纯度约束）；
  [ADR-0058](./ADR-0058-planned-batch-execution.md)（批次交付流程）；
  [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md)（契约写作约定）；
  [ADR-0061](./ADR-0061-device-return-contract.md)（设备归还契约——按实际启用的 init 足迹与冻结版本判定，本 ADR 不改其判据）；
  [ADR-0067](./ADR-0067-project-log-profile-and-param-layering.md)（项目日志预设与 `log_prepare` 前置分层）；
  [ADR-0068](./ADR-0068-specialty-segment-evidence.md)（段级证据——按 setup/finish 动作识别覆盖，本 ADR 不改其判据）；
  [`docs/design/2026-12-07-domain-and-frontend-ia-redesign.md`](../design/2026-12-07-domain-and-frontend-ia-redesign.md)（领域关系与前端 IA 重构总纲）；
  `#4388`、`#4182`；
  `backend/models/project.py`、`backend/models/plan.py`、`backend/services/plan_run_offline_policy.py`、`backend/services/plan_dispatcher_core.py`、`backend/services/script_tags.py`、`backend/agent/contracts/device_return.py`、`backend/agent/contracts/segment_evidence.py`、`backend/api/routes/pipeline.py`、`backend/api/routes/plans.py`、`backend/schemas/pipeline_templates/aging_ddr.json`、`backend/schemas/pipeline_templates/flash_unisoc.json`、`backend/schemas/pipeline_templates/flash_unisoc_bsl.json`

---

## 1. 背景与现状实证（基线 `origin/main@a40f9684c`）

### 1.1 专项分类元数据的分散现状与关键边界

在现行代码中，与「稳定性专项分类」相关的元数据分散在多个文件，且缺失 `aging-ddr` 与 `flash` 两枚规范键：

| 现行落点 | 当前现状（基线 `a40f9684c` 实证） | 实际缺口 |
|---|---|---|
| `backend/models/project.py:93-105` + 迁移种子 | 数据库 `specialty` 表含 `id / key / display_name / sort_order` 四列，种子仅 6 键（`mtbf / power-cycle / monkey / sleep / gpu / ops`）；`GET /api/v1/specialties`（`plans.py:881-892`）与前端 `types.ts:1606-1610` 仅返回 3 字段（`key / display_name / sort_order`） | `aging-ddr` 与 `flash` 无独立专项键，被归入 `ops` |
| `backend/api/routes/pipeline.py:25-32` + 13 套模板 JSON | `KNOWN_SPECIALTY_KEYS` 硬编码 6 键（测试白名单在 `test_pipeline_templates_stages.py:156-164`）；`aging_ddr.json`、`flash_unisoc.json`、`flash_unisoc_bsl.json` 均标为 `specialty_key: "ops"` | 模板页与后续项目矩阵无法把 Aging DDR 与刷机独立归类 |
| `backend/services/script_tags.py:39-103` | `aging_ddr_*` 与 `flash_*` 均标注 `specialties=("ops",)`（代码注释明确写「mapped to ops until dedicated specialty is seeded」） | 脚本筛选器无法按 Aging DDR 或刷机过滤 |
| `backend/services/plan_run_offline_policy.py:26-34` | 硬编码 `_OFFLINE_EXPECTED_SPECIALTIES = {"power-cycle"}`，对 Aging DDR 与刷机完全依赖脚本名集合与前缀兜底 | 专项默认离线属性未统一登记；同时必须保留任意标签下夹带刷机/重启脚本的脚本级兜底与巡检 `max_offline_seconds` 覆写 |
| `backend/services/plan_dispatcher_core.py:1111-1128` | `build_plan_snapshot` 冻结了 `plan` 的基础属性，但**未冻结 `specialty_key`** | 历史 `PlanRun` 在原 `Plan` 修改专项分类后发生统计漂移 |
| `.agents/skills/stability-plan-launch/SKILL.md` | 仅以人工 SOP 规定稳定性专项 `init` 阶段需配置 `check_device` / `sync_device_time` / `log_prepare` | 编辑器缺少基于专项的只读软自检与一键草稿补齐 |

### 1.2 核心架构边界：分类标签 ≠ 执行安全足迹

第 1 轮复核实证证实，「Plan 在列表中归属哪个专项标签」与「Plan 实际启用的步骤在设备上建立过什么足迹或安全义务」属于**两层正交事实**：

- 同标为 `power-cycle` 的内置 `powercycle_adb.json`（宿主 ADB 驱动）在设备端不建立 APK 足迹、无 `powercycle_disarm` 步骤，现行 `validate_onboarded_teardown_shape` 合法通过，且 `segment_evidence.py` 标记为 `uncovered_host_adb`；
- 反之，一个标为 `ops` 的 Plan 若包含启用的 `mtbf_setup` 或 `powercycle_setup`，仍受 ADR-0030 v1.8 套件门禁与 ADR-0061 归还形态硬拒约束；
- 一个标为 `monkey` 的 Plan 若在 `init` 夹带 `flash_firmware`，在离线策略上仍属于刷机预期离线 `(True, 0)`。

因此，本 ADR 严格将 `specialty_registry.py` 定位为**分类字典、默认模板、默认离线策略与非阻断软契约的单一元数据真源**，绝不以专项标签替代 ADR-0030 / ADR-0061 / ADR-0068 基于实际步骤与足迹的执行安全硬门禁。

---

## 2. 决策

> 以下 D1–D5 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 单一共享专项分类注册表 `backend/agent/contracts/specialty_registry.py`（ADR-0054）

1. 实施者必须在 `backend/agent/contracts/specialty_registry.py` 建立稳定性专项分类的单一静态不可变注册表（`SPECIALTY_REGISTRY: Mapping[str, SpecialtySpec]`），涵盖以下 8 个规范专项键：`monkey`、`mtbf`、`power-cycle`、`sleep`、`gpu`、`aging-ddr`、`flash`、`ops`。
2. 实施者必须通过幂等 Alembic 种子迁移在 `specialty` 表补齐 `aging-ddr`（显示名「Aging DDR」）与 `flash`（显示名「刷机」）两行，并添加单元测试双向校验空库迁移后的 `specialty` 键集合与 `SPECIALTY_REGISTRY` 键集合完全一致。
3. 实施者必须在每条 `SpecialtySpec`（frozen dataclass）中显式声明以下只读分类与软契约元数据：
   - `key`（规范专项键）、`display_name`（中性中文显示名）、`sort_order`（展示序）；
   - `offline_expected: bool`（该专项的默认离线预期：`power-cycle`、`aging-ddr`、`flash` 为 `True`，其余为 `False`；不替代脚本级回退）；
   - `default_abnormal_offline_seconds: int`（`offline_expected=False` 且步骤未显式覆写 `max_offline_seconds` 时的默认阈值，默认 `1800`）；
   - `requires_standard_presteps: bool`（是否纳入稳定性专项标准公共前置软检查：`monkey`、`mtbf`、`power-cycle`、`sleep`、`gpu`、`aging-ddr` 为 `True`，`flash`、`ops` 为 `False`）；
   - `default_template: Optional[str]`（关联 `backend/schemas/pipeline_templates/*.json` 的默认模板名）；
   - `standard_presteps: tuple[StandardPrestepSpec, ...]`（仅用于软提示与无状态草稿合成的标准公共前置定义，含 `stage="init"`、`script_name` 与推荐最低版本基准，如 `check_device`、`sync_device_time`、`log_prepare`，对齐基线已合入的 `log_prepare@1.2.0`）。
4. 实施者必须保证 `backend/agent/contracts/specialty_registry.py` 严格遵守 ADR-0054 D2 与 C6 纯度约束：仅可以依赖 Python 标准库及同目录 `backend/agent/contracts/*` 契约模块，不得导入 SQLAlchemy、`backend.models`、`backend.services` 或执行磁盘/网络 I/O。

### D2 既有分类消费方收敛与快照冻结

1. 实施者必须将以下既有分类消费方对齐至 `specialty_registry.py`，不得再维护彼此分裂的专项键集合：
   - `backend/api/routes/pipeline.py`：`KNOWN_SPECIALTY_KEYS` 改从 `SPECIALTY_REGISTRY` 派生（同步更新 `backend/tests/api/test_pipeline_templates_stages.py`）；
   - `backend/schemas/pipeline_templates/`：将 `aging_ddr.json` 迁至 `specialty_key: "aging-ddr"`，将 `flash_unisoc.json` 与 `flash_unisoc_bsl.json` 迁至 `specialty_key: "flash"`，其余 10 套模板保持各自现有分类不变；
   - `backend/services/script_tags.py`：将 `aging_ddr_*` 的 `specialties` 更新为 `("aging-ddr",)`，将 `flash_*` 的 `specialties` 更新为 `("flash",)`，其余脚本标签保持兼容；
   - `backend/services/plan_run_offline_policy.py`：默认专项离线预期与默认阈值改从 `SPECIALTY_REGISTRY` 读取；同时控制面必须继续保留**任意专项标签下**的脚本名/前缀离线兜底（使诸如 `monkey` 夹带 `flash_firmware` 仍判定 `(True, 0)`）以及快照 `patrol` 步骤中显式 `max_offline_seconds`（含 `0`）覆写优先级；
   - `backend/api/routes/plans.py`（`GET /api/v1/specialties`）：保持既有 3 字段（`key`、`display_name`、`sort_order`）向后兼容（不新增未承诺的 `id` 字段），并附加只读 `contract` 对象。
2. 控制面必须在 `build_plan_snapshot`（`backend/services/plan_dispatcher_core.py`）的 `plan` 块中冻结 `specialty_key`（取自派发时刻 `plan.specialty.key`，未设专项时为 `None`），使历史 `PlanRun` 的离线策略、结果汇总与项目矩阵均不受后续修改 `Plan.specialty_id` 影响；对缺少 `plan.specialty_key` 的历史快照，控制面可以继续按既有回退链读取。

### D3 安全硬门禁归属边界、软警告与无状态草稿前置合成

1. **执行安全与正确性硬门禁保持按步骤/足迹判定（不按专项标签替代）**：
   - 控制面必须继续完全依据 ADR-0030 v1.8（`plan_dispatcher_core.py` / `plan_dispatcher_sync.py` 检查启用的 `mtbf_*` 步骤）执行 MTBF 套件绑定硬拒，不得仅凭 `Plan.specialty_id == mtbf` 或跳过非 `mtbf` 标签的 `mtbf_*` 步骤做套件硬拒；
   - 控制面必须继续完全依据 ADR-0061（`device_return.py::validate_onboarded_teardown_shape`，覆盖新建、`append-chain-tail` 与更新路径，并保留 `usb_net` 缺显式 disarm 例外与 ADR-0061 D2.9 冻结 job 版本角色判定）按实际启用的 init 足迹执行归还形态硬拒，不得仅凭 `Plan.specialty_id == power-cycle` 拒绝 `powercycle_adb` 等无设备 APK 足迹的合法模板；
   - 控制面必须继续完全依据 ADR-0068（`segment_evidence.py` 按 setup/finish 动作识别覆盖）判定段级证据覆盖（`powercycle_adb` 保持 `uncovered_host_adb`）。
2. **基于专项分类的软警告（非阻断）**：
   - 当 `spec.requires_standard_presteps == True` 时，控制面必须在 `Plan` 详情与保存响应中附带只读 `contract_warnings` 列表（例如缺失 `check_device` / `sync_device_time` / `log_prepare`，或标准前置版本低于当前推荐基准版本）；
   - 控制面不得因 `contract_warnings` 阻断新建、更新、`append-chain-tail` 或派发存量 `Plan`。
3. **显式 `PlanStep` 透明性与纯无状态草稿合成接口**：
   - 实施者必须继续将所有标准公共前置以显式 `PlanStep` 行持久化在 `plan_step` 表中（ADR-0020）；控制面与 Agent 均不得在派发或执行期隐式注入未落库的公共步骤；
   - 控制面必须提供纯无状态草稿合成接口 `POST /api/v1/plans/sync-standard-presteps-draft`（与 `POST /api/v1/plans/parameter-projection` 同范式，仅登录可读、零数据库写入），接收 `{specialty_key, steps}`，返回合成后的 `steps` 与变更摘要，并遵守以下不变式：
     1. 当 `specialty_key` 对应的 `requires_standard_presteps == False`（含 `flash`、`ops` 或空专项）时，原样返回输入步骤且不插入公共前置；
     2. 仅补齐缺失的标准前置步骤或将过期标准前置版本升级至控制面当前活跃推荐版本，保留用户已配置的非冲突 `PlanStep.params` 与全部专项核心步骤；
     3. 遵守 `clean_env` 顺序约束（若草稿含 `clean_env`，将 `log_prepare` 排布在 `clean_env` 之后，与既有模板前置顺序测试一致）；
     4. 重复调用保持幂等；前端预览合成 diff 后，统一经既有 `PUT /api/v1/plans/{id}` 或 `POST /api/v1/plans` 落库（自动复用既有 owner/admin 鉴权、`Plan` 行锁、`expected_updated_at` 乐观并发、步骤校验与同事务审计）。

### D4 只读元数据接口与前端分层渲染约定

1. 控制面在 `GET /api/v1/specialties` 返回的每条记录中必须保留既有 `key`、`display_name`、`sort_order` 三字段，并附加只读 `contract` 块（包含 `offline_expected`、`default_abnormal_offline_seconds`、`requires_standard_presteps`、`default_template` 与 `standard_presteps` 列表）。
2. 前端「测试方案（`PlanEditPage`）」实施者必须仅依据 `GET /api/v1/specialties` 返回的 `standard_presteps` 集合将显式 `PlanStep` 列表视觉分组为「标准前置步骤（默认紧凑折叠，用户可以一键展开逐项编辑）」与「专项核心步骤」，不得在前端硬编码第二套专项前置清单。

### D5 明确不做与复议触发条件

以下各项均不在本 ADR 范围内，实施者不得在本 ADR 落地单元中执行：

1. 不得新增运行时在线增删改 `specialty` 字典或动态改写专项契约的写 API（专项增减必须继续经代码 PR 与 Alembic 迁移发布）；
2. 不得以专项分类标签替代 ADR-0030、ADR-0061 或 ADR-0068 既有的步骤/足迹硬门禁；
3. 不得新增直接写数据库的 `POST /api/v1/plans/{id}/sync-standard-presteps` 持久化旁路（统一走无状态草稿合成 + 既有 `PUT/POST /api/v1/plans` 落库）；
4. 不得在迁移中静默改写存量历史 `Plan` 的 `specialty_id`、`PlanStep.params` 或 `script_version`。

复议触发条件：
- 若多站点（ADR-0041）出现不同站点需要差异化标准前置版本基准 → 规划者可以复议按站点只读覆盖层，但不得破坏控制面与 Agent 共享契约的确定性；
- 若未来出现由非研发人员自助注册全新测试专项的产品需求 → 规划者可以另立 ADR 评估元数据驱动专项扩展边界。

---

## 3. 备选方案与权衡

| 方案 | 做法 | 不选的原因 |
|---|---|---|
| 方案 A（以专项标签统一驱动 ADR-0030/0061 硬拒） | 标 `power-cycle` 一律要求 `powercycle_disarm`，标 `mtbf` 一律要求套件 | 第 1 轮复核实证会直接误拒合法的 `powercycle_adb.json`（无 APK 足迹），且会漏拒 `ops` 标签下含 `mtbf_setup` 的 Plan |
| 方案 B（新增持久化 `POST /plans/{id}/sync-standard-presteps`） | 后端直接修改数据库 `plan_step` 表 | 需要重复实现 `PUT /plans/{id}` 既有的 owner/admin 鉴权、行锁、`expected_updated_at` 乐观并发、全部步骤校验与审计事务，且用户无法先预览 diff |
| 方案 C（派发期隐式自动注入公共前置） | `PlanStep` 不存公共前置，派发时动态拼入 | 破坏 ADR-0020 显式编排透明性与 ADR-0060 L1 投影可解释性 |
| **选定方案（D1–D4）** | `specialty_registry.py` 纯静态分类/软契约真源 + 既有安全硬门禁按足迹/脚本保持唯一权威 + 无状态草稿合成 + 快照冻结 `specialty_key` | 零误拒零漏拒、满足 ADR-0054 C6 纯度、复用既有持久化与并发守卫、直接支撑前端分层编辑与 8 专项分类 |

---

## 4. 影响面与风险控制

- **数据库**：仅 1 份幂等向前迁移向 `specialty` 表补插 `aging-ddr` 与 `flash` 两行（`ON CONFLICT (key) DO NOTHING`），无锁表与历史数据改写；不静默改动存量 `plan.specialty_id`。
- **模板与脚本标签**：更新 3 份模板 JSON（`aging_ddr.json`、`flash_unisoc.json`、`flash_unisoc_bsl.json`）与 `script_tags.py` 中对应条目的专项归类；10 套既有稳定模板保持不动。
- **控制面与 Agent**：`specialty_registry.py` 位于 `backend/agent/contracts/`，随常规 `agent-code` 发布（ADR-0054），零新 env 键、零新发布单元；`build_plan_snapshot` 新增可空 `plan["specialty_key"]` 前向兼容。

---

## 5. 落地规划与边界反例（承接批次 B16 `#4388` W1-U2）

本 ADR 已于 2026-12-07 经独立复核通过并由 Owner 裁决转 `Accepted` v1.0，按批次 B16（`#4388`）**W1-U2** 单元落地，实施者必须覆盖以下边界反例测试：

1. **C6 纯度守卫**：AST 静态测试证实 `backend/agent/contracts/specialty_registry.py` 零 ORM/服务/网络导入；
2. **DB 种子、模板与标签等价**：空库执行 `alembic upgrade head` 后，`specialty` 表全量 `key` 集合精确等于 `set(SPECIALTY_REGISTRY.keys())`；13 套模板 JSON 与 `script_tags.py` 所有声明的专项键均属于 `SPECIALTY_REGISTRY`；
3. **安全硬门禁零误拒/零漏拒回归**：
   - 内置 `powercycle_adb` 模板（`specialty_key="power-cycle"`，无 APK disarm）新建与更新合法通过，且段级覆盖保持 `uncovered_host_adb`；
   - `specialty_key="ops"` 但含启用 `mtbf_setup` 的 Plan 仍因无套件被 ADR-0030 门禁拒绝；仅标 `mtbf` 但无 `mtbf_*` 步骤时不新增标签硬拒；
4. **离线策略完整回归**：
   - `power-cycle` / `aging-ddr` / `flash` 默认 `(True, 0)`；`monkey` / `mtbf` / `sleep` / `gpu` 默认 `(False, 1800)`；
   - `monkey` 夹带 `flash_firmware` 仍因脚本级回退返回 `(True, 0)`；
   - 巡检步骤显式 `max_offline_seconds=0` 或自定义值不被 `1800` 覆盖；
5. **无状态草稿前置合成与软警告**：
   - `sleep` 缺失 `sync_device_time` → 详情/保存附 `contract_warnings` 且不阻断保存；
   - 调用 `POST /api/v1/plans/sync-standard-presteps-draft` → 零 DB 写入、补齐缺失前置、升级旧版 `log_prepare` 至推荐活跃版本、保留原步骤自定义参数、遵守 `clean_env` 之后排布 `log_prepare`、二次调用幂等；
   - 对 `flash` / `ops` 调用合成接口 → 原样返回步骤不插前置；
6. **快照冻结与出参兼容**：`build_plan_snapshot` 冻结 `plan["specialty_key"]`；`GET /api/v1/specialties` 返回 8 项且每项保持 `key / display_name / sort_order`（不含 `id`）加 `contract` 块。

---

## 6. 关联实现与文档

- 批次载体：[#4388](https://github.com/DUElost/stability-test-platform/issues/4388)（B16 Track B Wave 1）、[#4182](https://github.com/DUElost/stability-test-platform/issues/4182)
- 领域与前端 IA 重构总纲：[`docs/design/2026-12-07-domain-and-frontend-ia-redesign.md`](../design/2026-12-07-domain-and-frontend-ia-redesign.md)
- 转 `Accepted` 同步传播清单（2026-12-07 已在同 PR `#4389` 完成）：
  1. [`docs/design/2026-semantic-ownership.md`](../design/2026-semantic-ownership.md)：已在 `project-taxonomy` 表行补齐本 ADR 第 2 节决策正文实锚（遵循 S15②/⑤，锚定标题在全文唯一命中）；
  2. [`docs/adr/README.md`](./README.md)：已将本 ADR 主表与 M7 看板状态翻转为 `Accepted` v1.0。
