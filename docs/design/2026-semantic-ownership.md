# 跨域语义归属索引（Ownership Authority）

- **状态**：Living（#2546 Closed 后升格；Ownership Authority + S15 已在 `main` 生效；非内容宪法）
- **日期**：2026-09-30
- **目的**：回答「这个概念/关系的定义权归谁」——**只做归属索引，不做内容宪法**
- **范围**：现行 **Accepted**（及同等生效）ADR 均可纳入索引；非仅 ADR-0033/0020
- **关联**：[#2546](https://github.com/DUElost/stability-test-platform/issues/2546)（Closed）；评审 `docs/reviews/REVIEW_SEMANTIC_OWNERSHIP_*`；[`adr/README.md`](../adr/README.md)

---

## 0. 权责边界（Ownership Authority only）

| 层 | 回答什么 | 本仓落点 |
|---|---|---|
| Registry | 谁正在实施 / 哪些 Execution 在协调窗口（决策归 Owner / 规划者，不进 Registry，ADR-0058 D10） | `execution-contract` / `ai_work.py` |
| **Semantic Ownership（本文）** | **谁拥有定义权（owner）** | 本文件表行 |
| Domain Authority | 事实/概念是什么 | 被指向的域内 ADR / design / 契约 |
| ADR | 采用什么方案 | `docs/adr/` |
| Code / Tests | 如何实现 | 源码与测试 |

> **Domain Authority 注记（N6 / F-07）**：仓内「冲突时以本文为准」的最强形态见 [`execution-contract.md`](../development/ai/execution-contract.md)（**操作规格**，可回溯修订 ADR）。其资格来自「该文即操作规格」，**不可**被本索引援引为自我授权先例——索引不是操作规格，不得抄条款、只可抄「操作规格才配挂该条款」这一资格判据。

**硬边界**：

1. 本文对**归属**拥有索引裁决权（表内一行一 owner；归属争议走 owner 人工裁决后**只改本文一行**）。
2. 本文对**内容**零裁决权：不解释「Log 是什么」「Merge 怎么跑」。
3. **禁止**书写「冲突时以本文为准」。跨文档/实现冲突时，仍以**代码与测试**为准，并以被指向的**域内文档**为内容权威（与 [`DOC-MAP.md`](../DOC-MAP.md) 一致）。
4. 本文**不得**新增细节解释列；细则一律链接到 owner 文档的结构化锚。

四分法（互不代表）：DOC-MAP = 目录粒度权威/归档；**本文 = 概念/关系粒度 owner 索引**；`AGENTS.md` 硬不变量 = 行为红线；`execution-contract` = 执行语义。

---

## 1. X1 / X2 / X3 最终口径（各一行）

| ID | 主题 | 选定口径 | 说明 |
|---|---|---|---|
| **X1** | 脚本「唯一权威」三处字面 | **内容** = ADR-0021 `### D4`；**运行时** = ADR-0033 `### D3`；`plan_snapshot` 步骤身份（`(script_name, script_version)` 等）= 派发时刻自 D4 冻结的**副本面**，**不是**第三权威源（快照**无** `script_meta` 键；#2856 / Mode C） | 采纳多数评审；0021 关联区括注已措辞降级（见 §8）；假键名勘误随 #2856 |
| **X2** | 日志域四层权威 | **四层都对**；表内分四行登记 + 路由行 `log-chain-map`。**不是冲突**，是缺可引用汇总 → [`2026-log-chain-global-semantics.md`](./2026-log-chain-global-semantics.md)。全链**地图/路由**见 [`2026-device-log-chain-contract.md`](./2026-device-log-chain-contract.md)（Living Contract，Ownership Authority only，**非**第五内容权威） | S15 **不得**把四层并存判成 ≥2 owner；`log-chain-map` **不得**当第五内容 owner |
| **X3** | merge 执行位置归属 | **现状登记** = ADR-0027 清单**第 7 条**；**中心存储模型** = ADR-0062（v1.2 已交付、v2.0 Accepted 2026-11-23 按 §9.2 分阶段激活；2026-11-02 取代 ADR-0053）；三阶段归档职责仍见 ADR-0025；**B1 迁 worker 触发后**结构面才归 ADR-0033 | 与 B0 相容；边行 `R-merge-locus` |

---

## 2. Tool vs Script vs Adapter（单行定义）

| 词 | 单行定义 |
|---|---|
| **Script** | DB **script catalog** 中可被 PlanStep 以 `script:<name>` **派发**的运行时单元（版本行、`param_schema`、capabilities）；运行时权威见 ADR-0033 D3 |
| **Tool** | **不入项目代码树**的外部工具/脚本/二进制/包（中心存储、站外发行物等）；见 ADR-0033 D0 |
| **Adapter** | 外置资产入平台后的**薄调用接缝**（argv/API 翻译、路径、退出码映射等）——**不是**并列的「可维护性架构」目标，只是接上外置物的必要胶水；见 ADR-0033 D4 |

**主判据（用户澄清 2026-09-18）**：

> 先确认**边界与落点**：外部工具与脚本**不进入项目代码本身**（不入 Git 业务树 / 不新族全量进 `scripts/`）。  
> Adapter 只回答「外置之后平台如何薄薄调用」，**不要**写成第二套哲学目标。

**产品口径（B/C 深嵌 + A/D 外置）**：

> **B / C**：深嵌的是**平台自研核心能力模块**（建平台前已自研、现为平台核心功能）——不是把厂商 CLI / 客户提交器源码拷进仓。  
> **A / D**：编排（+提权）在平台；原厂二进制 / 大包 **不入仓**。

---

## 3. 四类工具：入仓 vs 外置（修订）

**列含义**：左列 = 允许/应当进入平台代码树的能力；右列 = **外置、不入仓**的资产（括号内仅为调用接缝提示，非第二目标）。

| 类 | 平台应深嵌（入仓的自研/产品能力） | 外置 / 不入仓（含调用接缝） | 0033 宿主 | 口径 |
|---|---|---|---|---|
| **A. 专项测试** | PlanStep、Device Lease、退出码→步骤终态、`support_files`、param 版本化、specialty | 大体积专项包、APK、独立压测引擎本体（仓内仅薄调用 / Contract） | Tier 3 | 编排入仓 + 本体外置 |
| **B. 终端日志链** | **自研核心入仓**：DLE / `log_signal` / 分区与完备性 / merge 调度与编排 / 归档状态机 / 契约实现；去重·汇总的**平台侧**引擎与数据模型 | **不入仓**：厂商 scan/汇总 CLI 与二进制；§5.4 过渡例外目录不得当终态扩散。仓内可有薄 Adapter/`DedupMergeEngine` 接缝 | Tier 1+2 | 自研核心入仓；外部工具不入仓 |
| **C. JIRA 自动化** | **自研核心入仓**：草稿、策略、幂等/审计、回写 issue key、IssueTracker 闭环（ADR-0012） | **不入仓**：各客户 Jira 提交器/特化脚本本体。仓内可有薄接缝做字段映射；凭据不落设备端 | Tier 1 | 自研核心入仓；客户工具不入仓 |
| **D. 刷机自动化** | Plan 编排、指纹路由、固件仓库契约、刷前/刷后核验、`stp-agent-priv` 提权边界 | **不入仓**：SP_Flash_Tool 等原厂二进制、机型固件包（仓内仅调用接缝） | Tier 3 + 提权 | 编排/提权入仓 + 原厂外置 |

```text
主判据：外部工具/脚本 → 不入项目代码树
入仓：   平台自研核心（B/C）或编排/提权（A/D）
接缝：   Adapter = 调用外置资产的薄胶水（非并列架构目标）
红线：   D0 — 新族禁止全量复制进 scripts/
```

---

## 4. S15 可机读判据（表内；Accept-with-nits）

> S15 号位在 `check_governance_surface.py`：**已落地**（`check_ownership_table` / `check_ownership_domain_fields`，`--self-test` 含红绿样例）。文件缺失时跳过（便于叠合入）。

### 4.1 作用域（N3）

只校验**本表已登记且非 `TBD` 占位**的行。禁止从 ADR 散文推导「同一概念」。分层权威（X2）不得因字面「权威」并存而判红。

### 4.2 判据（①②③ 建表时立 · ④⑤⑦ 由 #3014 案 1A/2A 补齐）

| # | 判据 | 机读方式 | 分期 |
|---|---|---|---|
| **①** | 同一 `概念/关系` key **恰好一行** | 解析本文件表，按 key 唯一 | 表落地即绿 |
| **②** | 非 TBD 行的 `owner_anchor` **可解析且命中恰 1** | S15 自带解析器：`path` 存在 + 结构化定位；命中 0 或 >1 → 红。**禁止**复用 S2 验 `path:line` | 表落地即绿 |
| **③** | ADR 版本 bump 且头部**已写** `归属域：` → 本文件须同 PR 出现 | 字段驱动；未写字段不报错 | 已生效（休眠成因见 §7） |
| **④** | 每行 `复议触发器` **非空** | 解析第 5 列；空 / 仅 `—` → 红 | 已生效（#3014） |
| **⑤** | 锚目标若为 `docs/adr/ADR-*`，其头部状态**必须是 Accepted** | 复用 S12 的 `parse_adr_status_line`；非 Accepted 或无状态行 → 红。**非 ADR 目标**（design / development / 契约）只由 ② 管存在性与命中数 | 已生效（#3014） |
| **⑦** | **新建** ADR（头部日期 ≥ `2026-09-22`）必须写 `归属域：` 行 | 按头部日期 cutoff（同 S10 先例），**不追溯存量**；`归属域：n/a（理由）` 是合法逃生值 | 已生效（#3014） |

> **为什么上 ⑤ 而不是「行数 ≤N」自卡**（7f3504 阻断 3 的推荐替代在 #3014 被改判）：② 守得住「锚还在」，
> 守不住「锚还指向**有效**权威」。实例即 `ADR-0048 v1.0 → v1.1` 改 `### D1` 标题——旧锚命中 0、② 当场会红，
> 那次靠作者主动同步救回；而若哪天 owner 漂到 `Superseded` 或回退 `Proposed`，② **不会**报警。
> 行数不是维护性风险的真指标：本索引的价值恰在覆盖面（12 行 → 34 行），硬卡会造出 S14 文档注释里
> 明确排除的那种「红灯但不可修」死结。

### 4.3 锚书写格式

```text
<path> :: <结构化定位>
```

行号不进判据。引用他文可标行级豁免（理由必填）。

### 4.4 明确不做

- 不做锚点语义一致性证明（Referential ≠ Semantic Integrity）。**⑤ 不属越界**：它只读头部状态词，
  是结构判据；「该行 owner 是否仍是概念的真权威」依旧归人工裁决（§7 触发 + 本行复议触发器）。
- 不做「新双标必红」；新双标 → 加表行 + 逐对收口。

---

## 5. 生效 ADR 覆盖框架（全 ADR 索引，非两篇工具 ADR）

索引**目标集合** = `docs/adr/README.md` 中现行 **Accepted**（含 `Accepted v*` / `**Accepted**`）条目。Proposed / Superseded / Deprecated **不强制**入表；触碰升 Accepted 时按 §7 增补。

### 5.1 域覆盖矩阵（首批）

| 域 | 代表 Accepted ADR | 本表覆盖状态 |
|---|---|---|
| 控制面 / 执行分层 | 0001, 0006, 0014, 0016, 0017, 0018, 0054, 0073, 0074, 0075 | 已填关键行（ADR-0054/0075 跨语言契约 = `agent-cp-contracts`；ADR-0073 V2 六阶段 = `pipeline-action-model`；ADR-0074 控制面单异步池与 NATS = `control-plane-split`） |
| 状态机 / 租约 / 调度 | 0003, 0019, 0022, 0026, 0027, 0048, 0061, 0065, 0073, 0074 | 已填关键行（ADR-0061 设备归还 = §5.2 的 `device-return`；ADR-0065 统一收尾过渡态与临界区有界保护 = §5.2 的 `finishing-guard`） |
| Plan / 脚本 / 工具接入 | 0020, 0021, 0023, 0033, 0060, 0039→Proposed 不强制 | 已填 X1 相关 + flash；**不可变契约范围**此前无 owner（0020 正文 0 命中「不可变」）→ 本轮补 `script-version-immutability` |
| 日志 / 存储 / merge | 0025, 0028, 0032, 0062, 0076 + design 契约；全链地图 [`2026-device-log-chain-contract.md`](./2026-device-log-chain-contract.md) | 已填 X2/X3 + V2 零挂载对象存储（ADR-0076 归 `center-storage-model`）；Contract = 路由入口 |
| 后处理 / Jira | 0012, 0077 | 已填（深嵌口径见 §3；V2 双平台统一交付引擎归 ADR-0077） |
| 会话 / 安全 | 0024 | 已填 |
| 主机身份 / 提权 / 退役 / 安装 | 0035, 0037, 0038, 0040, 0044, 0071, 0075 | 已填关键行（ADR-0071 在 `network-supply` / `host-privilege-wrapper` 增补主机能力前置收敛与全入口窗口互斥锚；ADR-0075 补 V2 Go Agent 提权与自更新） |
| 可观测 / 通知 | 0011, 0036 | 已填关键行 |
| 项目 / 套件 / AI | 0029, 0030, 0031, 0067, 0072 | 已填（ADR-0067 v1.1 项目级日志预设与五层参数合并序、ADR-0072 v1.0 专项分类注册表与软契约 = §5.2 `project-taxonomy` 增补锚） |
| 配置 / 词表 / 站点 | 0042, 0045, 0041 | 已填 |
| 多 Harness 执行 | 0034, 0058；细则 `execution-contract` | 已填 |
| Schema / 审计 / 前端扩展 | 0008, 0015, 0013, 0078, 0079 | 0008/0015/0078/0079 已填实锚（`frontend-feature-expansion` 由 TBD 升格至 ADR-0078；前端专项结果视图插槽增补 `frontend-specialty-views` 至 ADR-0079） |
| 网络供给 / 资源池 | 0066, 0071 | 已填（ADR-0066 + ADR-0071 统一主机能力前置与 DB 即时准入锚定 §5.2 `network-supply`） |

> **不是**全量名词 Inventory：只登记「会影响架构决策或已出现双标风险」的概念/关系。其余 Accepted ADR 以矩阵 **TBD** 占位，增补纪律见 §7。

### 5.2 Ownership 表（预填 + 跨域扩展）

列约定：`key` 唯一；`kind` = `concept` | `relation`；`owner_anchor` 遵守 §4.3；`TBD` = 待触碰补锚。

| key | kind | 一句话 | owner_anchor | 复议触发器 |
|---|---|---|---|---|
| `control-plane-split` | concept | 控制面 vs Agent 执行面分层与 V2 控制面 `PG + NATS JetStream` 单异步池收敛（ADR-0074 v1.1：V2-S4 保持现网 V1 零影响并于 `15.201` 预演，Redis/SAQ/APScheduler/SocketIO 与过渡 sync 池在生产 V1→V2 切换后独立退役） | `docs/adr/ADR-0001-control-plane-and-agent-architecture.md :: ## 决策`；V2 控制面宪章 `docs/adr/ADR-0074-v2-control-plane-async-nats-jetstream.md :: ## 2. 决策` | 合并两面、回退双连接池、提前破坏现网 V1 中间件或改职责边界 |
| `agent-cp-contracts` | concept | Agent/控制面共享定义（V1 `backend/agent/contracts/` 与 V2 唯一 Protobuf 契约 `contracts/proto/agent_v2.proto`、Go Agent 托管与自更新） | `docs/adr/ADR-0054-agent-control-plane-shared-contracts.md :: ### D1 归属：\`backend/agent/contracts/\` 是双方共享定义的唯一归属`；V2 Go Agent 与 Protobuf 契约 `docs/adr/ADR-0075-v2-go-agent-and-privilege-runtime.md :: ## 2. 决策` | ADR-0054 §7 三条或跨语言 Protobuf 契约出现旁路漂移 |
| `pipeline-action-model` | concept | Pipeline 执行模型（V1 `script:` 与 V2 原生六阶段状态机、`builtin:*`/`script:*` 双形态及分级 `force` 中止；ADR-0073 v1.1：保留六阶段编排模型，V1 三段式兼容至生产 V1→V2 切换后独立退役） | `docs/adr/ADR-0014-pipeline-execution-engine.md :: ### 执行模型`；V2 六阶段宪章 `docs/adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md :: ## 2. 决策` | 恢复 `shell:` 等旁路、回退三段混装或未切量提前退役 V1 三段式 |
| `device-lease` | concept | Device Lease / fencing / 容量 | `docs/adr/ADR-0019-android-device-lease-and-capacity-scheduling.md :: ### 1. Device Lease 模型` | 改租约粒度或锁模型 |
| `plan-run-scaling` | concept | PlanRun 准入队列与四层调度不变量 | `docs/adr/ADR-0026-plan-execution-scaling.md :: ### 2. 四条不可破坏的不变量` | 破坏 QUEUED/permit 不变量 |
| `run-terminal-semantics` | concept | 执行终态语义（v1.1 三态：完成不判红、有失败=黄、abort=红） | `docs/adr/ADR-0048-execution-status-semantics-v2.md :: ### D1 终态语义：完成不判红，abort 才红（v1.1 三态，owner 确认）` | 重新引入阈值轴/设备失败判红 |
| `script-content` | concept | 脚本内容 / sha 对账权威 | `docs/adr/ADR-0021-script-content-alignment-gate.md :: ### D4 — 平台 DB 是脚本内容唯一权威` | 改 D4 |
| `script-runtime-catalog` | concept | 可派发 `(name, version)` 运行时权威（仅 `kind=script`；`kind=tool` 外部工具不入 catalog，ADR-0033 v1.15 / ADR-0051 v1.3） | `docs/adr/ADR-0033-tool-kit-ecosystem-integration.md :: ### D3：代码仓与工具资产包物理解耦（Manifest + Package Store）` | 第二套版本体系 |
| `script-meta-freeze` | concept | `plan_snapshot` 步骤身份冻结面；非独立权威（**无** `script_meta` 键；inventory key 名保留） | `docs/adr/ADR-0021-script-content-alignment-gate.md :: ## 引用 / 关联` | 再称「唯一权威」或把假键写成第三权威 |
| `script-version-immutability` | concept | 已发布**发布单元**「不可原地修改 / 删除」契约的**范围**（ADR-0051 D1：不可变性属于内容寻址包——脚本包与 `kind=tool` 工具包同一口径（D7），站点 `packages/` 只增不改由发布守卫执法（#3369 打包器 / #3379 `--publish`）；删除按 D5 继承 ADR-0039 D2/D3） | `docs/adr/ADR-0051-release-unit-and-content-addressing.md :: ### D1（核心）：发布单元 = 内容寻址包` | 多站点交付（ADR-0041）引入站点间包复制或 Package Store 迁出中心存储 → 复核「只增不改」执法点是否随迁（发布守卫只守本站点写入）（前两条触发器 Phase 2a / Phase 3 已兑现：script-versioning 改包口径、immutability 门禁退役、2026-09-26 去过渡句） |
| `plan-param-projection` | concept | 计划参数的生效值分层投影（L1 计划基线 / L2 冻结设计 / L3 逐 Job 下发 / L4 运行期解析）、显示状态与服务端安全投影、五值来源与确认指纹输入（ADR-0060 v1.2；确认指纹协议由 ADR-0067 v1.1 升级至 `stp-l1-v3:`），以及参数说明与 Plan 级设置登记表；参数值的五层合并序本身仍归 `project-taxonomy`（ADR-0029 / ADR-0067） | `docs/adr/ADR-0060-plan-parameter-meaning-and-effective-values.md :: ## 2. 决策` | 说明需由非开发人员高频编辑（重议 ADR-0060 方案丙）；出现新的派发期决定类型；新增 Agent 回报运行期取值的通路 |
| `device-return` | concept | 设备归还状态（设备 × 专项）、六值解除结果、欠账条目与占用不变量：任何结束路径后设备是否回到受控状态以经验证的设备侧回读为准，与 job 终态和租约状态正交；欠账由 `MAINTENANCE` 租约承载（租约机制本身仍归 `device-lease`） | `docs/adr/ADR-0061-device-return-contract.md :: ## 3. 决策` | 出现绕过统一入口释放 ACTIVE 租约的路径；专项接入不再要求设备侧回读；设备侧工具普遍支持执行体到期；人工放行或回读失败比例持续偏高 |
| `finishing-guard` | concept | 统一「收尾中（`finishing`）」过渡态投影集合（持久化 `status` 维持 `RUNNING`）、双子类型（`teardown_disarm` / `atomic_commit`）、`FinishingGuard` 两段同步许可仲裁与有界保护、两层冻结 `atomic_group` 及 `flash_integrity` 欠账隔离不变量（与 `device-return`、`run-terminal-semantics` 协同划界） | `docs/adr/ADR-0065-graceful-abort-critical-section-and-finishing-projection.md :: ## 2. 决策` | 在数据库 `status` 枚举新增过渡状态值；出现绕过 `FinishingGuard` 同步许可仲裁的刷机临界区；`#4198` 裁决引入机器级全进程树停止证明或宿主内核重启替代证明 |
| `network-supply` | concept | 统一网络供给模块（`wifi` 沿用 `resource_pool` 路由器池，`usb_net` 作为 `Agent host` 原生能力脱离建池直选（`resource_pool_id=NULL`）；正交 `egress` 出口策略）、首期收窄后的双入口控制（Plan 内置 `setup_network` 无池直连与自动 `teardown_network(mode='disarm')` 收尾、`/devices` 复用筛选+批量开关 `POST /api/v1/devices/bulk-usb-net`；`source="manual"` `usb_net` 无 TTL/不占 `MAINTENANCE` 租约且由兼容 `PlanRun` 复用不拆网、`flash_firmware` 认领前自动触发 `pre_flash_cleared` 清绑退网；`v2.0` 的 `device_desired_network` 与跨池策略自动恢复首期后置）、受管供网会话 `device_network_session`（`source ∈ {device, job, manual}`）、`usbnet_grant` 签发/续签/撤销屏障与宿主网桥三层隔离（与 `device-lease`、`device-return`、`host-privilege-wrapper`、`finishing-guard` 协同划界） | `docs/adr/ADR-0066-unified-network-supply-and-usb-net.md :: ## 2. 决策`；主机能力前置收敛、DB 策略即时准入与 `/hosts` 能力矩阵 `docs/adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md :: ## 决策` | Phase 1 非 root 设备引入本地 `VpnService` 回退；Phase 2 激活 `usb_net` 的 `vpn` 出口透明代理链路；出现绕过 `stp-agent-priv`、任务态 `DeviceLease` 互斥或允许带未退网 `usb_net` 刷机的路径 |
| `dle-record` | concept | 设备日志事件终态台账 | `docs/adr/ADR-0028-device-log-event-and-continuous-upload.md :: 唯一权威记录` | 改唯一记录主张 |
| `log-signal-stream` | concept | 异常事件权威流 | `docs/adr/ADR-0018-infrastructure-layer-framework-adoption.md :: \`log_signal\` 是异常事件权威流` | 旁路上报 |
| `dedup-pipeline-behavior` | concept | 并列 dedup/merge 行为与分区 | `docs/adr/ADR-0032-unisoc-mtk-parallel-dedup-pipelines.md :: ### D1：两条并列流水线，禁止交叉混用` | 混流水线 |
| `center-storage-model` | concept | 中心存储上送选择、问题 / 发生 / 代表身份、交付登记与留存回收边界（V1 归 ADR-0062 v2.2；V2 全网零挂载、单节点 S3 对象存储与单轨实时日志漏斗归 ADR-0076；v1.2 起含 4C 原始产物直传豁免 `zstd_verified=false` 与用户态带 `plan_run_id` 围栏只读列举/下载） | `docs/adr/ADR-0062-device-log-dedup-before-upload.md :: ## 5. 决策（按流转环节 S1–S11）`；V2 零挂载对象存储与日志漏斗 `docs/adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md :: ## 2. 决策` | 修改上送选择、代表证据或留存边界；竖切 3 退役 `CURRENT` 与全网挂载后撤除 ADR-0062 过渡锚 |
| `log-chain-map` | concept | 日志域全链**地图/路由入口**（Ownership Authority only；**非**第五内容权威） | `docs/design/2026-device-log-chain-contract.md :: ## 3. 阶段 owner 表（四层 + 后半段）` | 把 Contract 升格为内容宪法；与四层 ADR 抢定义权 |
| `R-merge-locus` | relation | `Merge ─executed_at→ 控制面实例` | `docs/adr/ADR-0027-control-plane-horizontal-scaling.md :: 7. **merge（\`run_merge_sync\`）为实例绑定操作**` | B1/B2/多实例互斥 |
| `R-merge-consumes-log` | relation | `Merge ─consumes→ scan/日志产物` | `docs/design/2026-scan-upload-merge-contract.md :: ## 控制面 merge` | 改输入集 |
| `R-tool-hosted-by-tier` | relation | `工具实现 ─hosted_by→ Tier` | `docs/adr/ADR-0033-tool-kit-ecosystem-integration.md :: ### D1：确立严格的三层工具宿主分类与生命周期隔离` | 新宿主层 |
| `flash-tool` | concept | 刷机工具族（0033 D1 已补登记） | `docs/adr/ADR-0033-tool-kit-ecosystem-integration.md :: 刷机补登记（v1.3 / #2546）`；提权 `docs/adr/ADR-0037-agent-host-privilege-boundary.md :: D5 flash 链运行时提权收敛`；USB 切电刷机（v1.0 / #3892）`docs/adr/ADR-0063-vbus-cycle-flash-without-adb.md :: ## 2. 决策`；主机固件本地缓存与全局传输限流（v1.0 / #4076）`docs/adr/ADR-0064-host-firmware-cache-and-transfer-pacing.md :: ## 2. 决策`；刷机前置收敛收编与共享契约探针（v1.0）`docs/adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md :: ### 5. 心跳能力探针、`/hosts` 能力矩阵投影与统一前端承接`；展锐 BSL VBUS 分支、SIGTERM 断电隔离与全速入口事件驱动（v1.2 / #4659、#4660）`docs/adr/ADR-0080-unisoc-bsl-vbus-flash-branch.md :: ## 2. 决策` | 新刷机二进制入仓；再改 Tier |
| `jira-post-completion` | concept | 后处理/Jira **平台核心闭环**（深嵌；V2 根任务树三维结束投影与 MTK/UNISOC 双平台统一交付引擎归 ADR-0077 v1.1：V2-S4 复用既有交付入口于 `15.201` 预演，旧单 `flock` 合并接口于生产 V1→V2 切换后独立退役） | `docs/adr/ADR-0012-post-completion-pipeline-jira-automation.md :: 第 1 层（✅ 已实现）`；V2 根树与双平台交付 `docs/adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md :: ## 2. 决策` | 第 2–3 层；客户方言回渗主干；破坏按 Build 隔离导出或未切量提前移除旧 `flock` 接口 |
| `session-cookie-csrf` | concept | Web 会话 / CSRF / refresh 吊销 | `docs/adr/ADR-0024-browser-session-security-hardening.md :: ## 决策` | 改 Secure/SameSite 边界 |
| `host-privilege-wrapper` | concept | Agent 主机单一提权入口 | `docs/adr/ADR-0037-agent-host-privilege-boundary.md :: ## 2. 决策`；热更新集成授权管理通道与受控配置回退（v1.0）`docs/adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md :: ### 3. 逐 `Agent host` 策略权威源、授权边界与禁用即时准入阻断` | 宽 sudoers 回流 |
| `host-retirement` | concept | 主机退役终态语义 | `docs/adr/ADR-0038-host-retirement-semantics.md :: ## 2. 决策` | DELETE 与 retire 再混 |
| `device-retirement` | concept | 设备退役终态语义（与主机退役正交） | `docs/adr/ADR-0057-device-retirement-semantics.md :: ## 7. 裁决记录（2026-09-26，owner 授权 Claude 裁决）；## 8. 实施记录（2026-09-27，#2962：A 陈旧度 + B 退役）` | 在 `DeviceStatus` 增退役值；出现送修 / 外借等第二种设备意图 |
| `terminal-fact-layer` | concept | 平台库长期事实层（签名 / 发生 / DLE 摘要 / 运行时长） | `docs/adr/ADR-0056-terminal-fact-layer.md :: ## 8. 裁决记录（2026-09-26，owner 授权 Claude 裁决）` | 事实行随 run 级联删除；单库事实表超出体量基线 |
| `notification-delivery` | concept | 通知投递成功/失败语义 | `docs/adr/ADR-0036-notification-delivery-semantics.md :: ### 2.1 投递管道（契约对象）` | 改 ACCEPTED≠DELIVERED |
| `execution-registry` | concept | 多 Harness Execution Registry / 三维状态 | `docs/adr/ADR-0034-multi-harness-execution-contract.md :: ### 2.3 状态模型：lifecycle × liveness × integration 三维正交 — 细则见契约 §3`；细则 `docs/development/ai/execution-contract.md :: ## 3. 状态模型（三维）与 transition table` | 改 Registry 为调度器 |
| `batch-delivery` | concept | 批次交付流程：Owner / 规划者 / 实施者 / 复核者 / 集成观察者的职责分层，与 Registry 协调域划界（只登记协调域内实施者；M2 域外实施走 PR 可见性） | `docs/adr/ADR-0058-planned-batch-execution.md :: ### D8 职责与工作面` | 非轴 1 业务批次 PR 漏写 `合入前复核：必须` 且零复核直合复发（按 #855 棘轮评估 `pr_review_gate.py` 追加轴 3）；高并发大 PR 查询限流或多账号复核身份隔离需求；helper 副本模型裁为 A/B；协调域外 PR 与域内实施者反复同文件冲突；D11 生效后同一单元复核超三轮未闭合 |
| `settings-bare-read` | concept | 配置读取收敛与裸读边界 | `docs/adr/ADR-0042-settings-convergence-and-bare-read-boundary.md :: ## 决策` | 新域绕过分域 settings |
| `risk-level-vocab` | concept | 风险对外词表 S/A/B | `docs/adr/ADR-0045-risk-level-vocabulary.md :: ## 2. 决策` | 多词表回流 |
| `project-taxonomy` | concept | TestProject / specialty 分类与 8 专项分类注册表软契约、派生归属 PRODUCT 维度（ADR-0029 v2.7：`project_model.match_type`，product 优先、model 回退；ADR-0072 v1.0 Accepted）与受控项目级日志预设 `TestProject.log_profile` 及唯一五层参数合并序（ADR-0067 v1.1 Accepted：含通用方案单归属自动派生、单次归属读快照与 `stp-l1-v3:`） | `docs/adr/ADR-0029-project-taxonomy-and-param-layering.md :: ### D2：项目实体 \`test_project\` — 单层身份 + 正交 facet`；项目日志预设与五层参数合并序 `docs/adr/ADR-0067-project-log-profile-and-param-layering.md :: ## 2. 决策`；专项分类注册表与软契约 `docs/adr/ADR-0072-specialty-registry-and-plan-contract.md :: ## 2. 决策` | 改 facet / 派生归属 / 扩展 `log_profile` 白名单或五层合并序 / 变更规范专项分类集合 |
| `multi-case-suite` | concept | test_suite / test_case 多用例 | `docs/adr/ADR-0030-multi-case-suite-management.md :: ### D1：用例集/用例建模为配置层实体，不进调度模型` | 用例进调度模型 |
| `platform-ai-assistant` | concept | 平台 AI 助手自治边界 | `docs/adr/ADR-0031-platform-ai-assistant.md :: ### D1：自治边界 = 运维风险四级（T0–T3）` | 越级自动执行 |
| `agent-host-identity` | concept | Agent 主机身份与凭据（现行接受边界） | `docs/adr/ADR-0035-agent-host-identity.md :: ## 3. 当前状态决策（立即生效）` | §6 升级触发 |
| `schema-alembic-only` | concept | Schema 迁移唯一路径 | `docs/adr/ADR-0008-schema-migration-governance-alembic-only.md :: ## 决策` | 旁路迁移 |
| `audit-log` | concept | 审计日志数据模型 | `docs/adr/ADR-0015-audit-log-system.md :: ### 数据模型` | 与 Y2 词表冲突时复核 |
| `site-delivery` | concept | 独立站点交付与隔离边界 | `docs/adr/ADR-0041-independent-site-delivery-and-management.md :: ### D1. 以独立站点作为运行与故障隔离边界` | 多站倒逼工具入仓 |
| `frontend-feature-expansion` | concept | 前端功能模块扩展与 V2 OpenAPI 自动生成类型、原生 WS/SSE 增量推流、高频实时掌控面及零挂载双段交付（ADR-0078 v1.2：摒弃重型六阶段前端编排/执行 UI，写面交由 V2-S5 无前端 Agent 触发，V1 物理退役后移至生产切量后；v1.2 D3.3 定向例外：非 admin 可经围栏/脱敏 4C 产物 API 在 `V2RunMonitoringPanel` 只读查看与下载） | `docs/adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md :: ## 2. 决策` | 恢复手写大文件 `types.ts` 漂移、引入并行前端框架、绕过 ADR-0024 鉴权、回流重型前端编排 UI 或提前破坏现网 V1 实时/类型路径 |
| `frontend-specialty-views` | concept | 前端专项结果展示架构（统一平台底座 + 按 `specialty_key` 装配的 3 个标准插槽 + 4 类数据形态原语复用；ADR-0079 v1.1 对齐 ADR-0078 v1.1 高频实时掌控面复用既有 `PlanRunDetailPage` 入口与独立子组件挂载；契约驱动、不以标签替代安全门禁） | `docs/adr/ADR-0079-frontend-specialty-view-slots.md :: ## 2. 决策` | 为单专项复制整套 `PlanRun` 页面壳子、在前端正则解析自由日志替代结构化 Schema，或四类原语无法覆盖新专项度量 |

---

## 6. 评审采纳对照（#2546 多 harness）

依据：`docs/reviews/REVIEW_SEMANTIC_OWNERSHIP_*` **八稿全量** = 004377（claude-code）· 7f3504（claude）· 0b6e98（CodeBuddy）· 497952（Cursor）· ae8cd9（Cursor/Composer）· 54cd71（Codex）· c42fb9（Antigravity）· e82515（Zcode）；另含 issue 评论 N1–N6。
> 本行此前只列六稿（漏 0b6e98、7f3504）——而这两稿各自贡献了**阻断级**修正（见 §6.1 末两行与 §6.2 的 S6 条目）。

### 6.1 已采纳

| 来源 | 结论 | 落点 |
|---|---|---|
| 多稿共识 | 方案 A Accept-with-nits；拒 B 全量 Inventory；C 保留为运行期路径 | 本文定位 |
| N1 / A-01 | Ownership Authority only；禁止「以本文为准」 | §0 |
| N2 | 表含关系边 | `R-merge-*` / `R-tool-hosted-by-tier` |
| N3 | S15 仅 monitored 表行 | §4.1 |
| N4 | Referential ≠ Semantic | §4.4 |
| N5 | ADR identity 不可变；仅 Superseded/Scoped/Historical | §7 |
| N6 | 五层模型 + Domain Authority「操作规格才配挂冲突条款」注记（F-07） | §0 表与注记 |
| S15 nits | 表内判据；不复用 S2；锚用结构化/` :: `；③字段驱动 | §4 |
| X1/X2/X3 | 评审推荐单行口径 | §1 |
| F-5 | flash 补登记 | `flash-tool` |
| 触碰即补 | `归属域` 不做一次扫全库 | §7、adr/README |
| 0b6e98（CodeBuddy，**此前未登记**） | 四处修订：冲突条款必须反转（F2）；`归属域` 改为「表 → ADR 反查」字段驱动（删 A② 必填）；S15 只留可机读判据（F3）；**膨胀上界不用 S6**（F6） | §0 硬边界、§4.2、§7、§6.2 S6 条 |
| 7f3504（claude-code，**此前未登记**） | 阻断 1–4：禁挂内容裁决条款；S15 不得复用 S2；**不得把按需表塞进 S6 常驻预算**；X1 裁决须换成真载体并把两处幽灵引用登记为勘误 | §0 硬边界、§4.2②、§6.2 S6 条、§8 |
| 本 PR（#2546 follow-up，codex） | 「不可变契约范围」入表——把 F-1 从口头纪律变成 S15 可拦的表行 | `script-version-immutability` |

### 6.2 未采纳 / 延后（及理由）

| 项 | 理由 |
|---|---|
| 本 PR 实现 S15 代码 | **已落地**（#2764） |
| `LINK_TREES += docs/adr`（e82515） | **已落地**（本轮）：修 ADR-0044/0045 幽灵链后纳入 |
| 首批强行纳入 Y1/Y2 全行（c42fb9） | #2546 非目标；`audit-log` 已有实锚，Y2 冲突时复核 |
| 方案 B / 全量抽名词 | 评审一致 Needs-revision |
| 本 PR 改 ADR-0033 D1 正文加 flash | **已落地**（#2764 / v1.3） |
| 合并/重编号 ADR | N5 / issue 纪律 |
| 一次补齐全部 ADR 头部 `归属域` | 字段驱动；假阳性面过大 |
| 前端 ADR-0013 实锚 | 本轮仍 TBD（不扩前端 Inventory） |
| S6 `RESIDENT_BUDGETS` 作本表膨胀上界（**issue 初稿与 N 系列均由立案方提出**） | **拒**，2 源共振（7f3504 阻断 3 + 0b6e98 F6）：S6 语义 = **常驻启动入口**预算，本表是 `docs/design/` 按需文档（`DOC-MAP` 自身亦不在该表内）；用语义错位的机制防膨胀，正是本单要治的病。**推荐替代 = S15 内「本表 ≤ N 行」自卡（零新机制）→ #3014 案 2 改判**：不卡行数，改上 ④⑤（见 §4.2），实测零 retroactive 红灯 |

### 6.3 用户相对初评的增量（本修订强制采纳）

| 修正 | 相对初评/分析稿 | 落点 |
|---|---|---|
| B/C **深嵌为主** | 纠正「引擎本体一律外置 / 只嵌调度契约」过窄说法 | §2–§3 |
| 索引覆盖**全部现行 Accepted ADR** | 纠正「像只服务 0033/0020」的窄框架 | §5.1 矩阵 + TBD 策略 |
| **外置 = 不入仓**（非「适配隔离哲学」） | 澄清右列主义是资产落点；Adapter 仅为调用接缝 | §2–§3 列名与主判据 |

---

## 7. ADR 头部字段与增补纪律

- 模板：`- 归属域：semantic-ownership <key>`（见 `docs/adr/README.md`）。
- **强制面（#3014 案 1A）**：**新建** ADR（头部日期 ≥ `2026-09-22`）**必须**写该字段；无对应概念时写
  `归属域：n/a（理由）`。**存量不追溯**，仍按下方「触碰即补」。判据 = S15⑦（按头部日期 cutoff，同 S10 先例）。
  > 立此条的成因：该字段自 09-18 起标「可选」，一天后实测 **1/51** 落地 → S15③ 从不触发、
  > 反向导航（「这篇 ADR 碰了哪些概念」）价值为零。**要么让它咬人，要么写清它不咬人**，不留错觉。
- **增补触发**（满足其一即补行或把 TBD 升实锚）：
  1. 新建 Accepted ADR；
  2. 既有 Accepted ADR 版本 bump 且触及跨域概念；
  3. 出现新的字面「唯一权威」双标或边无主；
  4. 矩阵中 TBD 域被实现 PR 触碰。
- **不做**一次性全库补齐；S15③仅对已写字段生效。
- ADR identity：失去主导权 → `Superseded` / `Scoped` / `Historical` only。

---

## 8. 域内措辞降级（nits；非决策改写）

| 位置 | 动作 |
|---|---|
| `ADR-0021` 关联区 `script_meta` 括注 | 已降级为冻结副本 / 非独立权威；假键名由 #2856 去掉（本索引 X1 / `script-meta-freeze` 同步） |
| ADR-0033 D1 无 flash | 本表 `flash-tool` 已指向 v1.3「刷机补登记」句；D1 Tier3 表已列 `flash_*` |
| `ADR-0039` 幽灵引用与「硬不变量」字样（基线 `479104a3`） | ① §1.1 已校正（明写「**不在** `## 硬不变量`；S11 第 12 锚覆盖在场性」）；② §1.3 与 D4 的幽灵 `plan_step.script_sha` → **已由 #2929 收**（真载体 = `PlanStep.script_name/version` + `step_trace` + `Script.content_sha256`）；③ D1 首句与 §4.3 落地序第 2 条的「`AGENTS.md` **硬不变量**」误标 → **已纠为总原则**（本轮；仍 **Proposed**，不升 Accepted；契约收窄与 `AGENTS.md`/门禁改写仍挂 `script-version-immutability` 行，待 #735 写操作齐后随 Accepted） |

---

## 9. 非目标

- 不替代 #2108；不改脚本版本树；不合并重编号 ADR。
- 0033 Phase 2 控制面 B5 样板（选项 A）已由他单落地（ADR-0033 v1.5）；本索引**不**承担包存储 / Phase 3 / 设备端样板。
- Y1/Y2 机制受益于本表，关单范围仍以触碰时补行为准。

---

## 10. 修订记录

| 日期 | 变更 |
|---|---|
| 2026-12-21 | **V2 宪章 5 份 ADR 统一升至 Accepted v1.1（`ADR-0073` / `ADR-0074` / `ADR-0077` / `ADR-0078` / `ADR-0079`，`#4576` v1.2 U0 / `#4571`）**：依 Owner 2026-12-21 裁定（`#4541#issuecomment-7903519608`、`#4523#issuecomment-7903520320`）与首轮复核 `#4584#issuecomment-7908415651` 跨 ADR 扫描收口——① `ADR-0078`（`frontend-feature-expansion`）保留 ADR-0073 六阶段编排模型，明确摒弃重型六阶段前端编排/执行 UI 构建（原生六阶段写面触发交由 `V2-S5` 无前端 Agent API + Skill，`4C` 保留为 `#4523` 独立一等切片），聚焦三大高频实时掌控面，登记 `FileServerPage` §5.2 窄只读插槽授权与 `15.201`（原 `8.31`）预演边界（现网 V1 零影响），并将 `python-socketio`/`socket.io-client`/`socketio.ASGIApp` 与存量手写 `types.ts` 物理退役后移至生产 V1→V2 切换后独立退役里程碑；② `ADR-0073`（`pipeline-action-model`）、`ADR-0074`（`control-plane-split`，闭合 `transitions.json` `exit=adr:ADR-0074#D1`）、`ADR-0077`（`jira-post-completion`）同步将 V1 三段式、Redis/SAQ/APScheduler/SocketIO 与旧单 `flock` 合并接口退役统一后移至生产切量后；③ `ADR-0079`（`frontend-specialty-views`）对齐 `ADR-0078 v1.1` 高频实时掌控面复用既有入口与独立子组件挂载；④ 清理 §9 陈旧的 `frontend-feature-expansion 仍 TBD` 项；上述 5 行实锚不变 |
| 2026-12-17 | **ADR-0071 v1.1 联合收敛裁决（`network-supply` / 协同 `host-privilege-wrapper`，#4392 `issuecomment-7730484069` / #4212 `issuecomment-7730505045`）**：增补 §3.6 与 §4.2「主机待用设施与设备占用分离」契约——控制面（`host_capabilities.py`、`host_maintenance.py`、`host_upgrade_gate.py`）与管理部署端（`converge_host_capabilities.yml`、`update_agent.yml`）共用统一受管状态探针 `usbnet_host_probe.py`，联合核对全源未释放会话（含终态 `JobInstance` 遗留 `source="job"` 会话）、Agent 本地义务、特权绑定与真实网桥成员（`/sys/class/net/br-stpusb-*/brif`）；已授权启用主机上零义务零绑定零成员的待用空桥可判为可收敛空闲，禁用/回退/移除出口/变更出口配置前须在维护窗口内先调用非 `--force` `stp-agent-priv usbnet-teardown` 再改写禁用配置并回读验证零残留；`network-supply` 与 `host-privilege-wrapper` 行锚点不变 |
| 2026-12-15 | **ADR-0066 v2.2 联合收敛裁决（`network-supply`，#4392 `issuecomment-7730484069` / #4212 `issuecomment-7730505045`）**：增补 D4.2 受控自动 root（MTK + `ro.debuggable=1` 有界执行 `adb root`、重连身份与物理口复核及真实 `id -u == 0` 回读，仅由本会话提权且安全时条件 `unroot`）、D4.3 结构化真实出口探针（兼容缺失 `getent`/`curl`，纯 TCP `nc -z` 不得标记 HTTP 成功）、D5.2 控制面确认后清账双路径（快路径 `usbnet_settlement_confirm` + 心跳幂等对账，保护历史 `RELEASING` 零误触 USB 与更新活跃会话隔离）及 D6.1 共享上游 DNS 默认契约 `backend/agent/contracts/usb_net.py`；`network-supply` 行锚点不变 |
| 2026-12-10 | **ADR-0076 v1.1（`V2-S1` 对象存储服务端泛化与双候选实测拍板）**：实测确认 MinIO 社区版 `dl.min.io` 返回 `410 Gone` 且 Docker Hub / Quay 公开镜像下架，经 8.31 机械盘对照压测（8 路并发 PUT 110.3 vs 34.4 MiB/s）与 `kill -9` 混沌校验后，D1 修订为标准 S3 SigV4 单节点对象存储（首选 Apache-2.0 单二进制 SeaweedFS `4.57+` `weed mini`，RustFS 保留为备选，8.31 独立预演先行后切 15.4）；`center-storage-model` 实锚不变 |
| 2026-12-10 | **V2 宪章 ADR-0073–0078 全量入表（Accepted v1.0，Owner 2026-12-09 裁决授权）**：增补六阶段工作流（`ADR-0073` → `pipeline-action-model`）、控制面 `PG + NATS JetStream` 单异步池（`ADR-0074` → `control-plane-split`）、Go Agent/提权器与 Protobuf 跨语言契约（`ADR-0075` → `agent-cp-contracts`）、全网零挂载 15.4 MinIO 与单轨实时日志漏斗（`ADR-0076` → `center-storage-model`）、根任务树三维结束投影与双平台统一 JIRA 交付（`ADR-0077` → `jira-post-completion`）、OpenAPI 自动生成前端类型与原生 WS/SSE 六阶段工作台（`ADR-0078` → `frontend-feature-expansion`，该行由 `TBD` 正式升格实锚） |
| 2026-12-08 | **ADR-0029 升至 v2.7（`project-taxonomy`）：归属增加 PRODUCT 维度**：`project_model` 回补 `match_type`（MODEL/PRODUCT），归属改为「先按 `device.product` 命中活跃 PRODUCT 成员行、miss 再按 `device.model` 命中 MODEL 行」；`uq_project_model_active` 按 `(match_type, lower(match_value))` 分键；全部归属读路径归口 `backend/services/project_attribution.py` 共享内核。首例：MLD-LX3-Movi / MLD-LX3-Entel → 新项目 V552SA（2026-12-07 Movi vbus 刷机战役派生需求，Agent Note `docs/notes/feature/2026-12-08-project-product-attribution.md`）。§5.2 `project-taxonomy` 行同步 v2.7 |
| 2026-12-07 | **ADR-0071 入表（Accepted v1.0，归属域 `network-supply`，协同 `host-privilege-wrapper` / `flash-tool`）**：经 PR #4381 独立复核通过（`93ca05471`）并由 Owner 同日裁决接受；§5.1「主机身份 / 提权 / 退役 / 安装」与「网络供给 / 资源池」补 `0071`，§5.2 `network-supply`、`host-privilege-wrapper` 与 `flash-tool` 行补 ADR-0071 实锚（按 ADR-0058 拆批待实施） |
| 2026-12-07 | **ADR-0072 入表（Accepted v1.0）与 ADR-0067 升至 Accepted v1.1（`project-taxonomy`，#4388 B16 W1-U1）**：经 PR `#4389` 第 2 轮权威独立复核（`83308b549`）与 R1 选项 a 增量闭合（`89e579c3a`）通过，Owner 同日裁决接受全文；§5.1「项目 / 套件 / AI」补 `0072`，§5.2 `project-taxonomy` 行补 ADR-0072 `## 2. 决策` 实锚并登记 ADR-0067 v1.1（通用 `Plan(project_id IS NULL)` 于 100% 有效设备单归属 `USER+ACTIVE` 项目时自动派生 `log_profile`、单次归属读快照与 R1 选项 a 报表归因对齐、`Plan → TestProject` `FOR SHARE` 锁序、`stp-l1-v3:` 协议升级），`plan-param-projection` 行同步注记 `stp-l1-v3:`（S15②/③/⑤） |
| 2026-12-02 | **ADR-0066 v2.1 首期收窄裁定（`network-supply`，#4212 `issuecomment-7338548399`）**：将 v2.0 收敛为直接可落地的 `B13-S1`/`B13-S2`/`B13-S3` 首期范围——保留 `usb_net` 脱离建池（`resource_pool_id=NULL`）、`/devices` 批量开关（`source="manual"` 无租约无 TTL，兼容 `PlanRun` 复用不拆网）与 `flash_firmware` `pre_flash_cleared` 自动退网，去掉独立选机弹窗并后置 `device_desired_network` 与跨池策略自动恢复；`network-supply` 行锚点不变 |
| 2026-12-02 | **ADR-0066 v2.0 修订草案（`network-supply`）**：确立 `device_desired_network` 设备期望网络态为主体（替代 4h `MAINTENANCE` 独占调试锁）并将 `usb_net` 脱离手工 `resource_pool` 建池直选（`resource_pool` 回归纯 `wifi` 池），同步补充刷机前自动清绑退网与心跳异步收敛契约；`network-supply` 行锚点不变 |
| 2026-12-01 | **ADR-0032 v1.3 与 ADR-0062 v2.2（#4280）**：UNISOC `CURRENT` 控制面 merge 入口由 `scan_result.py -d` 修订为已发布的 `Scan-Result-GT/2026.12.01+` `scan_result.py -merge_files_list <listfile>`（`-d` 在平铺 `*_org.xls` 上 `RC=1` 失败）；`center-storage-model` 行锚点不变，MTK 路径不变 |
| 2026-11-30 | **ADR-0062 v2.1 与 ADR-0032 v1.2（#4280）**：UNISOC `CURRENT` 控制面 merge 废止 MTK `start_log_scan -merge_files_list`，改走已发布的 Scan-Result-GT `scan_result.py -d`（ADR-0062 D6A / ADR-0032 D11）；`center-storage-model` 行补登 v2.1，锚点不变；MTK 路径不变，实现批次另开 |
| 2026-11-28 | **ADR-0037 v0.9 Accepted（`host-privilege-wrapper`）与 ADR-0066 v1.1 Accepted（`network-supply`）（#4212 / PR #4213）**：Owner 依据 PR #4213 四轮独立复核通过（`fd3b30640`）裁决采纳 ADR-0037 D10（`usbnet-*` 受限提权子命令、禁用全拒与 `usbnet-status` 暴露撤销屏障、仅按 `device_serial` 单调水位与按出口 `min_allowed_iat_by_egress` 屏障、可执行 sysfs 校验、隔离前置两阶段提交与 `usbnet-teardown` 零残留关闭、三层网桥隔离；§4 不变量随 U3 实现合入转正）及 ADR-0066 v1.1 D6 勘误；`host-privilege-wrapper` 与 `network-supply` 锚点不变 |
| 2026-11-28 | **ADR-0067 入表（Accepted v1.0，归属域 `project-taxonomy`）并同步 ADR-0029 v2.6 / ADR-0060 v1.2**：经 PR #4214 第 2 轮权威独立复核通过（`41810324e`）并由 Owner 同日裁决接受（§7 终裁首批仅 `log_profile`、`timezone` 留于 `sync_device_time`、`#3823`/`#4042` 继续外置）；§5.1「项目 / 套件 / AI」补 `0067`，§5.2 `project-taxonomy` 行补 ADR-0067 `## 2. 决策` 实锚，`plan-param-projection` 行同步 ADR-0060 v1.2（五值 `ParamSource` 与 `stp-l1-v2` 指纹输入） |
| 2026-11-27 | **ADR-0066 入表（Accepted v1.0，归属域 `network-supply`）**：经 PR #4185 第四轮独立复核通过（`f6e9252e1`）并由 Owner 同日裁决接受（含 Phase 1 允许登记 `wifi+vpn` 池）；§5.1 新增「网络供给 / 资源池」补 `0066`，§5.2 补 `network-supply` 行锚定 `## 2. 决策`（与 `device-lease`、`device-return`、`host-privilege-wrapper`、`finishing-guard` 协同划界） |
| 2026-11-27 | **ADR-0065 入表（Accepted v1.0，归属域 `finishing-guard`）**：经 PR #4178 最终收口独立复核通过（`7208809580`、`207f298f4`）并由 Owner 同日裁决接受；§5.1「状态机 / 租约 / 调度」补 `0065`，§5.2 补 `finishing-guard` 行锚定 `## 2. 决策`（与 `device-return`、`run-terminal-semantics` 协同划界；P1-3 深度停止证明拆出至 `#4198`） |
| 2026-11-23 | ADR-0062 v2.0（Accepted，归属域 `center-storage-model`）：经六轮独立复核通过并于同日由 Owner 裁决接受，增补 UNISOC 并入 `DEDUP_FIRST`、中心挂载强门控与阶段 D 退出（按 §9.2 阶段 A–D 分阶段激活）；`center-storage-model` 行按 S15⑤ 恢复 `## 5. 决策（按流转环节 S1–S11）` 实锚 |
| 2026-09-18 | 初稿：方案 A + Ownership only + X1/X2/X3 + 四类嵌入 + flash + S15 + 12 行 |
| 2026-09-18 | **用户三点修正**：B/C 深嵌为主；Accepted ADR 全覆盖框架 + 扩表/TBD；评审采纳对照 §6 |
| 2026-09-18 | **外置措辞澄清**：主判据=不入项目代码树；右列改名「外置/不入仓」；Adapter=薄调用接缝非第二目标 |
| 2026-09-18 | follow-up：S15 门禁落地；ADR-0033 v1.3 D1 flash 补登记；`flash-tool` 锚改指 0033 |
| 2026-09-18 | TBD 七行升实锚；保留 `frontend-feature-expansion` TBD；`LINK_TREES += docs/adr` + 修 0044/0045 幽灵链 |
| 2026-09-19 | 增 `log-chain-map`：Device Log Chain Contract = 全链地图/路由入口（非第五内容权威）；X2 口径同步 |
| 2026-09-20 | #2546 Closed 后：**Draft → Living**；补 N6/F-07 Domain Authority 注记；§9 纠 Phase 2 过时表述（选项 A 已他单落地） |
| 2026-09-20 | X1 / `script-meta-freeze`：去掉幽灵 `plan_snapshot.script_meta` 假键名，对齐 #2856 / Mode C（步骤身份冻结面） |
| 2026-09-20 | **#2546 follow-up（codex）**：补 `script-version-immutability` 行（F-1 机制化）；§6 依据行改八稿全量并补登 0b6e98 / 7f3504；§6.2 登记「S6 作膨胀上界」被 2 源拒 + 推荐替代未落地；§8 登记 ADR-0039 三处状态（含 `:66`/`:149` 残留） |
| 2026-09-20 | ADR-0039 D1 / §4.3「硬不变量」误标 → **总原则**；§8 ②/#2929 与 ③ 收口（仍 Proposed，不升 Accepted） |
| 2026-09-21 | **#3014 案 1A + 2A（codex）**：S15 增 ④（触发器非空）/ ⑤（ADR 型锚状态须 Accepted）/ ⑦（新建 ADR 必填 `归属域`，cutoff `2026-09-22`，不追溯）；§4.2 记「为什么是 ⑤ 而不是行数卡」；§6.2 改判行数自卡；§7 定强制面。`--self-test` 新增 6 条红/绿样例，`--check` 全绿（零 retroactive 红灯） |
| 2026-09-26 | **ADR-0054 入表（claude）**：补 `agent-cp-contracts` 行——§7 触发 1（新建 Accepted ADR），且 ADR-0054 §8 的「视需要补 owner 行」随 C3 基线清零一并收口 |
| 2026-09-26 | **ADR-0054 入表（claude）· 矩阵收口**：§5.1「控制面 / 执行分层」代表 ADR 补 `0054`，覆盖状态列指向 §5.2 的 `agent-cp-contracts` 行（承接上一条登记） |
| 2026-09-28 | §0 Registry 行「谁正在决定」改为「谁正在实施 / 哪些 Execution 在协调窗口」（ADR-0058 D10：决策归 Owner / 规划者，不进 Registry） |
| 2026-09-28 | **ADR-0058 入表（claude）**：补 `batch-delivery` 行（新建 Accepted ADR，§7 触发 1）；§5.1「多 Harness 执行」代表 ADR 补 `0058`——`execution-registry` 管实施 Execution 的协调，`batch-delivery` 管其上游的规划 / 复核 / 激活职责与协调域划界 |
| 2026-09-29 | ADR-0058 v1.1（落地记录勘误，决策无改动）：`batch-delivery` 行锚点（D8）与分层不变，仅登记版本变化 |
| 2026-09-29 | ADR-0058 v1.2（D2 增补规划者「设计权 ≠ 裁决权」：模型级问题先设计目标模型、既有 ADR 是证据与迁移约束；裁决权划分不变）：`batch-delivery` 行锚点（D8）与分层不变，仅登记版本变化 |
| 2026-09-30 | ADR-0058 v1.3 / ADR-0034 v1.15（M2）：`batch-delivery` D8 定实施职责，D10 定域内登记/域外 PR 可见性与对称前检；`execution-registry` 的字段与状态机归属不变，云端实施不写本地 Registry |
| 2026-10-10 | ADR-0058 v1.4（D11 有界验收与复核收敛，#3649）：`batch-delivery` 行锚点（D8）与分层不变；复议触发补「D11 生效后同一单元复核超三轮未闭合」 |
| 2026-10-10 | ADR-0060 v1.1（#3652 Owner 裁决：`barrier_max_wait_seconds` 未设为 `env_fallback` 继承主机策略，不是 `unset_definite`「无硬顶」）：`plan-param-projection` 行锚点（`## 2. 决策`）与分层不变，仅登记版本变化 |
| 2026-10-14 | **ADR-0061 入表（claude）**：补 `device-return` 行（新建 Accepted ADR，§7 触发 1；与 `device-lease` 分工：租约机制归 ADR-0019，设备归还事实与欠账语义归 ADR-0061）；§5.1「状态机 / 租约 / 调度」代表 ADR 补 `0061` |
| 2026-10-15 | ADR-0058 v1.5（运行记录，决策无改动）：验证期以 B5（#3653）闭合结束，B6（#3723）起常态运行；`batch-delivery` 行锚点（D8）与分层不变，仅登记版本变化 |
| 2026-10-26 | ADR-0058 v1.6（D12 方案粒度与实施自由，只在 B7 试行，#3798）：`batch-delivery` 行锚点（D8）与分层不变；实施者在 B7 内获得 scope 与验收清单内的实现自由，职责划分不变 |
| 2026-10-29 | ADR-0058 v1.7（D12 转为常态，增补判据前检与停止条件分级，#3798 / #3809）：`batch-delivery` 行锚点（D8）与分层不变；规划者可对「判据不符」类停止裁定续行，安全停止仍只由 Owner 裁定 |
| 2026-10-17 | ADR-0061 v1.1（claude，Owner 授权规划者裁决 #3751）：D3 第 8 条替换为解除的有界保护，新增 D1 第 9 条、D2 第 7–9 条、D8 第 8 条；`device-return` 行锚点（`## 3. 决策`）与分工不变，仅登记版本变化 |
| 2026-11-10 | ADR-0063 v0.11（claude，Proposed，归属域 `flash-tool`）：D4 第 6 条串行守卫订正为只计仍在刷机的作业（阶段 B 真机验收 PlanRun 1242 发现与 INIT→PATROL barrier 死锁）；`flash-tool` 行锚点不变，ADR-0063 转 Accepted 时再按 §7 补锚 |
| 2026-11-10 | ADR-0063 v0.12 与 ADR-0061 v1.2（claude，Owner 裁定选甲）：ADR-0063 新增 D5 第 3 条、ADR-0061 D6 第 1 条增补——vbus 刷机作业的 init 残留检查推迟到刷机成功之后；`flash-tool` 与 `device-return` 行锚点与分工不变，仅登记版本变化 |
| 2026-11-10 | ADR-0063 v1.0 转 Accepted 与 ADR-0037 v0.7（claude，Owner 裁定；阶段 B 真机验收 PlanRun 1245 通过）：`flash-tool` 行按 §7 补 ADR-0063 `## 2. 决策` 锚；ADR-0037 D8 `usb-power` 生效，`flash-tool` 提权锚不变 |
| 2026-11-10 | ADR-0063 v1.1（claude，15.93 实测 V5 `-p` 可用）：D3 第 4 条订正为 V5 与 V6 都带 `-p` 并核对回显绑定口；`flash-tool` 行锚点与分工不变，仅登记版本变化 |
| 2026-11-10 | ADR-0063 v1.2（claude，Owner 选甲，#3918）：新增 D7 槽位 USB 在位观测与派发页选择关机设备；`flash-tool` 行锚点与分工不变，仅登记版本变化 |
| 2026-11-10 | ADR-0063 v1.3（claude，Owner 选方案 1，PlanRun 1255）：D3 第 4 条补写 V5 行缓冲启动与 tty → 口历史核对（`flash_firmware` 1.4.2）；`flash-tool` 行锚点与分工不变，仅登记版本变化 |
| 2026-12-02 | ADR-0063 v1.4（cursor，Accepted，归属域 `flash-tool`）：由 ADR-0069 v1.0 D2.3 修订 D4.6——主机刷机并发上限统一归口 `K-Lane`（默认 `K=1`），`vbus_slots` 降级为离线候选开关门控；`flash-tool` 行锚点与分工不变，仅登记版本变化 |
| 2026-12-02 | ADR-0063 v1.5（cursor，Accepted，归属域 `flash-tool`，#4339）：D3 允许必要情况下 `verify_version=false`；`flash-tool` 行锚点与分工不变，仅登记版本变化 |
| 2026-12-02 | ADR-0069 v1.0（cursor，Accepted，#4276，`归属域：n/a`）：经 PR #4288 第 3 轮权威独立复核通过后 Owner 裁决转 Accepted；刷机通道调度跨越控制面 claim、回收器与 Agent 执行引擎，不新增独立语义域，故不登记新归属行 |
| 2026-12-02 | ADR-0070 v1.0 转 Accepted（antigravity，Owner 裁决，#4296，`归属域：n/a`）：PR #4313 第 2 轮独立复核通过后转正，并定清 `next_plan_id` / `on_fail_plan_id` 并行独立幂等防环与 `manual_attach` 保留原 `run_type`；`归属域：n/a` 不进 §5.2 域行 |
| 2026-12-02 | ADR-0058 v1.8（D13 双轨规划、Gate-0 入口首审、L4 真实用户入口验收与 #3950–#3953 收口，Owner 2026-12-02 裁决）：`batch-delivery` 行锚点（D8）与分层不变，不新增 Registry 字段或队列门禁，仅登记版本变化与验收主体独立边界 |
| 2026-12-25 | ADR-0058 v1.9（D6 实证复发收口：#4622 / PR #4648 落地 FIFO 极窄双轴机械复核闸门，Owner 2026-12-24 选项 A 裁决）：`batch-delivery` 行锚点（D8）与分层不变，不新增 Registry 字段或 required checks，仅登记版本变化、同步 `batch-delivery` 复议触发器至 §6 v1.9 轴 3 棘轮与高危/自证 PR 的队列前置机械拦截边界 |
| 2026-12-31 | ADR-0051 v1.10（Owner 2026-12-31 裁决，#4757）：D8 过渡登记簿门禁（`tools/dev/check_transitions.py`）取消 `due` 到期红灯阻断、改为仅输出提醒，并移除 4 条历史 V1 过渡项（保留期问题转出至 #4757）；`script-version-immutability` 行锚点（D1）与包不可变契约范围不变，仅登记版本变化 |
| 2027-01-01 | **ADR-0076 v1.2 与 ADR-0078 v1.2（4C 自定义产物直传豁免与用户态只读面，批次 `V2-S6` U2 `#4769` / 载体 `#4767` v1.2，Owner `8251615848` 裁定）**：`ADR-0076` 新增 D6 登记 `stp-custom-artifacts` 原始字节流直传豁免（`UploadFileRaw` `zstd_verified=false`）与登录态只读列举/预签名下载契约（`plan_run_id` 围栏、200/503 脱敏降级、`attachment` 响应头、KV `job4c.<id>` 与同 epoch PG 合并规则、`v2.custom_artifact.uploaded` 事件）；`ADR-0078` D3 新增第 6–11 条登记 D3.3 定向例外（非 admin 可经上述用户态端点在 `V2RunMonitoringPanel` 读取 4C 子面板，零新前端路由/菜单、零改 `types.ts`）；`center-storage-model` 与 `frontend-feature-expansion` 两行锚点（`## 2. 决策`）与归属 key 不变，仅同步摘要与版本 |
