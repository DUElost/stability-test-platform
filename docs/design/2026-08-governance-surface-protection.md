# 技术设计：治理面防护两层方案（C-G1 落地）

- **状态**：Living（2026-08-26 初版；2026-10-02 补 #3516 Claude scoped hook 接线与覆盖边界）
- **日期**：2026-08-26
- **上游**：[`reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_synthesis.md`](../reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_synthesis.md) C-G1 / D1–D5 + 逐项审计裁决（同日四项用户裁决见 §8）
- **Agent Note**：[`../notes/process/2026-08-26-governance-surface-protection.md`](../notes/process/2026-08-26-governance-surface-protection.md)

---

## 1. 问题定义

治理面 = `CLAUDE.md` / `AGENTS.md` / Harness 适配说明 /
`.cursor/rules/*.mdc` / AI 门禁 workflow。
它是所有 AI 会话行为的上游事实源，却是唯一无回归防护的层：代码侧有六项
required checks，治理面改动靠「下次 agent 犯蠢」暴露。已有实付事故：
CLAUDE.md `@import` 写在中文行内静默失效（人肉 `/context` 才发现）。

`approvals=0` 后机器门禁是合入唯一事实源（synthesis D1），其行为契约全部编码
在治理面——治理面回归即门禁语义漂移，因此本方案是「守 gate 的 gate」。

## 2. 分层裁决（借鉴而非照搬 playbook）

博客「continuous evals 作合并门禁」的隐含前提——多写者、变更高频、auto mode
默认工作态——本项目一条不满足；唯一真实事故样本（@import 行内）是**确定性可
检**的。故：

| 层 | 形态 | 挂载 | 依据类型 |
|----|------|------|----------|
| **L0 结构门禁** | 确定性文本检查，当前成员以 `check_governance_surface.py` 为准 | 阻塞：ci.yml lint job + run_gates `check:quick/pr` | 〔证〕真实事故/实测断链/常驻上下文回膨胀 |
| 本地护栏 | opt-in Git hooks + Claude settings 凭据写保护/破坏性 Git 检测 | Git hooks 必须显式启用；Harness 触发需独立取证 | 〔证〕离线/真实 command 测试不等于会话接线 |
| backstop 机械摘要 | 失败 issue 附红灯 job+step / 日志链接 / compare 区间 | 事件驱动 | 〔证〕现有 body 无定位要素 |
| **L1 行为 evals** | **已移除（2026-09-06）**：不变量保全由 L0 新增 S11 承接；语义传导/标准化分诊/多 Harness 摄取验证残余缺口见 #855；恢复锚点与决策见移除 note | — | 〔证〕能力分解评估（08-27 曾 12/12 全绿当瘦身安全网；09-05 后唯一环境 CLI 故障不可用） |

L1 重议触发条件：治理面写者 >1 人，或 auto mode 成为默认工作态。
（2026-09-06 已裁决移除而非升格；重开条件与补全方向见 #855。）

### 2.1 权威与传导（#3516 v1.2）

根 `AGENTS.md` 是共享 Safety / Workflow Kernel 的唯一启动源；scoped 文件只叠加领域
约束，任何任务均先获得 root，AEE 再叠加 Agent。当前八条硬不变量/S11 是迁移状态，
不是永久 always-on 架构承诺；本单不迁出或复制它们。方法归 skill/runbook，领域事实
归代码/权威文档；adapter 只传导，hook/gate/test 只执行有明示 scope 的机器检查。
host-local 凭据与权限不入库，只按已授权范围做 preflight，不由本模型授予生产写权限。

规范与强制状态分开：同职责/同 scope 要求语义等价，不要求每个 Harness 使用同一种
hook。不可验证的安全检查不能静默当 PASS；质量红灯不能阻止修复该红灯的编辑，未完成
验证仍为 pending / UNVERIFIED。scoped 指针、配置文件和 S8 只证明结构，继承/事件触发须真实
Harness × cwd 证据；低频探针与确定性反例回归不恢复已退役的常驻 L1 eval 门禁。

## 3. L0 规则明细（`tools/dev/check_governance_surface.py`）

| # | 规则 | 判定 | 锚定 |
|---|------|------|------|
| S1 | CLAUDE.md `@import` 独占一行（反引号包裹视为文档转义放行；跳过 ``` 围栏）且目标存在 | BLOCK | @import 行内失效事故 |
| S2 | 根治理文档、文档地图、scoped CLAUDE 与 Harness 按需入口的相对链接目标存在（percent-decode、跳锚点） | BLOCK | DOC-MAP 实测断链（落地首日抓到真断链一条：DOC-MAP→ADR-0030 的 `../adr/` 层级错误） |
| S3 | `.mdc` frontmatter 三字段齐全语义合法（值剥离包裹引号后判空） | BLOCK | 坏 frontmatter=规则静默不加载，与 S1 同故障类 |
| S4 | `pr-agent.yml` **不得存在**（advisory review 已下线；回潮须独立裁决） | BLOCK | 2026-09-16 下线：零真拦截 + 合入不等审查；取代原五锚点防误删 |
| S5 | ci.yml 的 PR 门禁 job id 与 AGENTS.md 六项记载互检（CodeQL 无 workflow 文件，只查文档侧） | BLOCK | 五稿评审均人工核对过的事实固化 |
| S6 | AGENTS ≤80 行/8KB、CLAUDE ≤60 行/6KB、每个 Cursor rule ≤30 行/3KB；Harness 总索引、执行契约与 scoped CLAUDE 各有独立预算（v1.12 契约分层后：正文 execution-contract.md 210 行/24500、规范附录 200 行/20000——语义面收紧、细则进附录） | BLOCK | Requirement 无关细节曾让常驻链超过 50KB；超预算必须迁往按需文档 |
| S7 | `.claude/skills/*/SKILL.md` frontmatter 的 name 与目录一致且 description 非空 | BLOCK | 错误 frontmatter 会让技能静默不可见 |
| S8 | scoped `CLAUDE.md` 必须解析到同目录普通 `AGENTS.md` 真身，拒绝外指/断链/自循环；根仍兼容恰含 `@AGENTS.md` 的旧 import 形态（当前根为 symlink） | BLOCK | #3558 校验实际 canonical target；结构通过不证明 Harness 已加载 |
| S9 | AGENTS/CLAUDE 只允许固定启动级二级章节，禁止三级章节 | BLOCK | 体量预算只能限制总量，章节白名单进一步阻止领域知识重新常驻 |
| S10 | class 目录内 Agent Note 必须日期命名 `yyyy-mm-dd-<主题>.md`（#854）；2026-09-05 起新增 Agent Note 的 Status/Class 头部与 class 目录一致，且四节（Decision/Alternatives/Verification/Revisit）齐备 | BLOCK | 197 份存量中 78 份格式不统一；新门禁只阻止继续新增，不批量改写历史；非日期命名改名即可绕过头部校验 |
| S11 | AGENTS.md 硬不变量 + 总原则「已发布脚本不可删改」锚点（12 条锚串）逐条在场 | BLOCK | 2026-09-06 随 L1 移除引入：L0 此前对不变量整条删除/改写全盲（S9 只查章节名、S6 只查体量）；S4 锚点同模式；2026-09-20 补第 12 锚（#2546 / e82515 F5：该句在 `## 总原则`、此前无覆盖；ADR-0039 Accepted 同 PR 改写） |
| S12 | ADR 索引一致性：头部状态行 ↔ adr/README 主表/DOC-MAP/M7 看板（status 词级 + 规范位版本），头部行 ↔ 版本记录块**最新版本**（项目符块与 `## 修订记录` 表格都读；表格**锚「版本」列**——整章取 token 会把正文列里的跨 ADR 引用算成自己的版本；取版本号最大而不按书写位置取末项——各形态书写顺序不一致）；**头部状态行须在场且可解析**（#1524：键位粗体 `- **状态**：` 是执行契约文档形态、表格 `Status` 行都取行失败 → 该 ADR 静默退出全部索引校验，ADR-0035/ADR-0022 实测无覆盖）；**索引行状态 cell 也须在场且可解析**（#2035：`**Accepted**` 粗体形态与裸词不等 → 该行静默退出状态比对，2026-09-16 实核 8 行——开单时点 5 行，其后新增的 ADR-0041..0044 沿用该风格；归一剥标记，判据不变）；**反向也查**（#2304：索引面带规范位版本而头部没有 → 报——此前只查「头部有版本时索引面是否跟上」，README 的版本前缀在头部无版本时是无权威可比的孤值，ADR-0031 实测） | BLOCK | 2026-09-07 随 #867 收口引入：ADR 版本 bump 漏同步索引已五次复发（#861 修两处、DOC-MAP/adr/README 再漏），且出现文内形态（头部行停 v1.3 而版本记录块已 v1.6）；版本约束仅限头部行携带规范位版本（**Status（vX.Y）** / **Status**（vX.Y：）），注解散文 token 不算 |
| S13 | 执行契约版本一致性：`execution-contract.md` 状态行 `Living vX.Y` ↔ 自身版本记录**首项** ↔ 规范附录「当前 vX.Y」↔ DOC-MAP 执行契约行 | BLOCK | 2026-09-10 随 #1238 引入：执行契约不是 ADR，S12 不覆盖它，而同类漂移已复发三次（2026-09-07 七日审计 5 残面 / v1.4 note 收口存量漂移 / #1232–#1238 期间「加了 v1.11 变更条目却没改 Living token」）；解析需排除 `ADR-0034-multi-harness-execution-contract.md` 的文件名同子串误命中 |
| S14 | 代码注释里的 ADR 版本引用 ∈ 该 ADR **已发布版本集合**（版本记录块 token ∪ `## 修订记录` 章节 token ∪ 头部规范位版本）；头部不带规范位版本者不约束（同 S12）；只绑 ADR 号后**首个** `vX.Y`；`backend/agent/scripts/`（内容冻结，改即触发 immutability 门禁）整枝跳过——**永久豁免**，排除面现有 6 处（`mtbf_setup` v1.0.0–v1.4.1 各一处 `ADR-0029 v2.2`），随版本退役自然淘汰（#2250 登记） | BLOCK | 2026-09-15 随 #2154 收口引入（ADR-0043 升 v1.1 时注释漏改一处，只能人肉 grep）；2026-09-16 判据放宽（#2249）：旧判据「== 头部规范位版本」在头部 bump 后把**刻意引用历史版本**的合法注释判红（ADR-0032 头部 v0.9、代码引 v0.8 即现实例），并使「给头部补版本」的努力制造大面积红灯（#2250）→ 覆盖缺口永久化。集合取三种书写形态：单行罗列 / 缩进续行（ADR-0035）/ 缩进子项（ADR-0038、0042），外加 `## 修订记录` 表格 7 篇（列布局三种）——只读其中一种会漏掉整篇 ADR 的已发布版本 |

检查器自身由 `--self-test` 守护：每条规则一红一绿样例双向验证
（verify-before-asserting；自测曾真逮到 S3 引号值误判空的非空 bug）。

## 4. 接线

- `scripts/run_gates.py`：`gov-surface` 入 `check:quick` / `check:pr`；
  专项 `check:gov`（现组成 `[gov-surface, harness-ingest]`；原 `gov-evals`
  于 2026-09-06 移除，`harness-ingest` 于 2026-09-07 并入，原 `gov-skills`
  于 2026-12-21 随 HOLLOW 体系退役移除，`FULL_EXCLUDE` 除外）。
  `#2659` 更正：此前写作「`:214` `FULL_EXCLUDE`」——**行号不是稳定标识**（该文件随
  gate 增删频繁移动，实测已由 214 → 322）。改引**符号名** `FULL_EXCLUDE`
  （定义于 `scripts/run_gates.py`，`check:full` = `GATES − FULL_EXCLUDE`）。
- `ci.yml` lint job：脚本不可变检查之后追加的治理/门禁类步骤包括「差异面不变量检查」
  （invariant-diff，BLOCK）、「分层检查」（仓库根 `.importlinter` 的 import 边界合约，`lint-imports`）、
  「孤立 ORM 模型检查」（`check_orphan_models.py`，含 `--self-test`）、「上帝文件行数封顶检查」
  （`check_god_files_ceiling.py`）、「局部 import 棘轮检查」、「治理面结构检查(C-G1 L0)」（含
  `--self-test`）与「Execution Registry 自测」。
  **步骤数以 `ci.yml` 为准**——本段只列举**治理/门禁类**步骤，不声称穷尽（该 job 另含
  依赖安装、ESLint/Ruff、knip、空行注入污染、alembic revision 不可变、内网主机地址检查等）。
  `#2659` 更正：此前写「**五步**」且漏列窗口内新增的多项，**计数与清单双失准**；
  改为**不写总数、按类别列举 + 指向 `ci.yml`**，避免每新增一个步骤就产生漂移。

## 5. 本地护栏

1. **opt-in git pre-commit 第 4 项（启用后）**：暂存集中命中 `backend/agent/scripts/*/v*/*`
   且 diff-filter=MD（修改/删除 HEAD 中已存在文件）即 BLOCK；新建版本目录(A)
   放行。git 层对全部引擎中立，补上 ruff exclude 只护 lint 工具、CI 分钟级才兜
   底的现场空白。激活状态与临时仓库自检见 [Git hooks 的 opt-in 状态](../development/repository-workflow.md#git-hooks-的-opt-in-状态与自检)；未配置 hooksPath 不能声称当前提交已被检查。
2. **`.claude/settings.json`**：当前 permissions.deny 列出四个凭据路径的
   `Edit`（`.env.backend`、`**/.env`、`**/*.pem`、`//home/debian13/hosts.ini`），未列 `Write` 或 `Read`。
   不把这些条目泛化为完整凭据写保护——`docs/operations/production-diagnostics.md` 定义经授权的只读
   诊断边界，禁读会砍掉合法运维工作流；误改风险由 deny + gitignore 双层覆盖。`.gitignore` 由整目录
   忽略改为选择性放行 `settings.json` 与 `skills/`。
3. **skill 试点 `.claude/skills/test-env-self-check/`**：测试与环境自检分步清单
   （解释器/测试库红线/快速短路/WSL ADB）。D4 薄适配约束：只列操作与命令，
   权威理由留在按需开发文档；各 Harness 的发现/触发边界见 [适配基线](../development/ai/harness-adapters.md)。
   `.agents/skills` 是兼容发现入口，不是第二份内容，也不以文件存在证明真实消费。

## 6. backstop 机械摘要

`main-ci-backstop.yml`：透传 `ci_run_id`/`main_sha` 输出；notify-failure 追加
三要素——① 红灯 job 及失败步骤名清单；② CI run 日志链接；③
`compare/<parent>...<main>` 疑似变更区间。纯 GH API，**有意不含 LLM 分诊**
（失败事件稀有 + 单人读得懂机械要素；扩展位留在 job 注释）。

**归因（#2333，2026-09-16 增）**：① 改为由归因步骤在 **重跑前**快照回传（重跑会重置
job 结论，重跑后重查在转绿时直接变空）；并**新增「归因」节**——失败 job 自动 rerun 一次 →
机械分类 **flake**（重跑转绿 → 进"去 flake"，**不进入**前移评估）/ **确定性缺陷**
（重跑仍红 → 才进入前移评估），重跑仍红时附失败用例名（机械 grep，取不到则**逐 job 显式**
写原因）。分类是「相等/不等」的机械判断，故**仍不做 LLM 分诊**。实现、三条硬约束
（重跑前取证据 / 只重跑一次 / 归因失败不得打掉通知）与验证见
[`2026-09-16-backstop-attribution-rerun-classification.md`](../notes/process/2026-09-16-backstop-attribution-rerun-classification.md)。

## 7. L1 行为 evals（已移除，2026-09-06）

> **状态：Removed。** 工具本体（`tools/dev/run_gov_evals.py` +
> `gov_evals_cases.yaml`）已删除，决策依据与恢复锚点见
> [`2026-09-06-gov-eval-l1-removal.md`](../notes/simplification/2026-09-06-gov-eval-l1-removal.md)；
> 不变量保全由 L0 S11 承接，残余缺口已按**强制力覆盖图**口径收口（§7.1，
> #855）。以下为移除时的机制留档。

- **答题人**：`claude -p` 无工具会话在仓库根运行——测端到端摄取
  （自动加载 + import 解析），非文本包含性检查；不给工具是因为要测
  「治理面→会话知识」传导而非检索能力。引擎留 `--engine` 扩展位（api 填充式
  只在需要 CI 冒烟时实现）。
- **判卷人**：cases.yaml 出题即定死的 expect_any/forbid 正则；永不使用 LLM judge。
- **规模**：10 条封闭式启动契约（表名单数 / 唯一 action / lifecycle 键 /
  Pydantic v2 / python -m pytest / 生产库禁区 / 脚本不可变 / default_params /
  Agent Note 四节 / 禁手动 Merge），每条标注〔证〕或〔约〕来源。ADB 端口与生产
  env 文件等 Requirement 特定知识改由按需文档承载，不再要求无工具启动会话记忆。
- **运行参数**（实测校准）：workers=2 + 单问 timeout 300s——3 并发曾使部分调用
  连续撞超时；重载机器上单问可达数分钟。
- **首日校准教训两条**（已写入 cases.yaml 抬头注释）：
  1. forbid 词避开否定搭配：「不可用」命中裸 `可用` 正则（sole-action-type 首跑翻车；
     能被 expect_any 承载的不重复设 forbid）；
  2. 调用异常路径必须显式 graded 标记落报告——v1 用 `"pass" not in result` 判断，
     初值已含该键导致超时被静默吞成"无原因 FAIL"。
- **验收演示**：`run_gov_evals.py --self-test` 判卷逻辑双向自证；实际注入攻击
  （改坏治理面）由 L0 在 CI 级拦截，L1 定位语义级传导损伤。

### 7.1 后继形态：强制力覆盖图（#855 收口，2026-09-07）

不恢复常驻 L1/连续金丝雀。#3516 v1.2 要求低频真实 Harness 探针证明传导与触发，
并把已复现反例转为确定性回归；测量本身不产生强制力。下面区分有明示 scope 的
机械拒绝（enforced）、部分覆盖（partial）、仅结构/契约（structural）和无已知
机械覆盖的差集（residual）。字段不是新 Registry 状态，未取得真实触发证据仍为 UNVERIFIED。

**AGENTS.md 硬不变量的强制力来源分类**（证据见行内引用；「差集」= 只依赖
模型读了 AGENTS.md 并自觉遵守的部分）：

| 不变量 | 强制力 | 证据 | 处置 |
|---|---|---|---|
| ASGI 入口 `socketio.ASGIApp` | 当前装配可核实；错误装配不一定导致启动失败，不能代替专项行为证据 | `backend/main.py` 的 `app` 装配 | structural；其它装配形态的拒绝仍 residual |
| Pipeline 顶层 lifecycle；action 唯一 `script:<name>` | 执行入口拒绝 stages/phases/缺 lifecycle 与不支持的 action | `backend/agent/pipeline_engine.py` 的 `execute` / `_execute_step` | enforced（该执行入口） |
| Plan 不存 lifecycle（dispatcher 组装） | 当前 schema 未定义生命周期存储字段，不是任意写入口的拒绝器 | plan schema / dispatcher | structural |
| Redis 只承载队列与瞬时通信 | 无 | — | **residual**（review 兜底） |
| 生产类环境 cookie / SameSite / CSRF（internal Secure 例外） | 启动校验拒绝不安全配置，CSRF 中间件保护 cookie 写请求 | `backend/core/security.py` 的 `validate_production_auth_cookie_settings`；`backend/api/middleware/csrf.py` | enforced（校验/中间件适用 scope） |
| Pydantic v2 only | PR 新增行中策展的 v1 API 模式 BLOCK，不声称穷尽所有写法 | `tools/dev/check_invariant_diff.py` | partial；未登记形态/存量范围 residual |
| 新建业务表名单数（历史表例外） | 新增迁移行的策展模式；空库迁移不拦表名复数 | 同上 | partial（新增行范围）；历史例外见数据模型 |
| 已存在版本 `default_params` 不可变 | `update_script` 拒绝改变为 422；发布包另由 manifest append-only/包一致性保护 | `backend/api/routes/scripts.py`；`check_tool_manifest.py` / `check_script_packages.py` | enforced（该 API）；其它写入口不能由此推断已覆盖 |
| 前端 `types.ts` 与后端 schema 同步 | 部分：**登记的 Pydantic 响应模型 ↔ TS 接口**双向对拍（`tests/test_api_response_shape_contract.py` 轴线 C；覆盖范围＝该文件 `_MODEL_PAIRS` 显式登记的配对——**数量随登记变化，不在此复制**）。`ok({...})` 手搓 dict 端点与未登记模型仍无强制力 | `frontend/package.json` 无生成器 | **部分已强制 / 其余 residual**（review 兜底） |
| 项目 Python / pytest 内存保护 | G1 gate/shell wrapper 共用 `scripts/run_pytest.py`；缺 cgroup 限制即拒绝；稳定解释器入口由 #3566 / draft #3567 承接 | `scripts/run_pytest.py` / `scripts/run_gates.py` | enforced（保护 runner scope）；绕过 runner 的直接调用仍 residual |
| 凭据读取与生产诊断边界 | 根禁止无关凭据访问；诊断按 `production-diagnostics.md` 与只读 skill。Claude versioned deny 只列四个路径的 Edit，不能证明所有写入被拦或每次读取获授权 | `.claude/settings.json`；诊断权威文档 | partial（Edit 条目）；读取授权仅 structural，无关/未授权读取 residual |
| 共享工作树的破坏性 Git | Claude PreToolUse 接 shell-aware 守卫；root/Agent/AEE 三个启动入口以 symlink 共用根设置，command 从会话所在 Git 根定位检查器；opt-in reference-transaction 只观测 stash | `check_destructive_git.py`；`.claude/settings.json`；[scoped 接线与真实实验](../notes/bug-fix/2026-10-02-claude-deep-hook-3516.md) | partial（三入口真实触发按实验版本取证）；其它 cwd 直接启动、已知间接执行缺口及未验证平台仍 residual；其它 Harness 仅 structural |
| FIFO / 不由实施者自行启用 auto-merge | 队列 workflow/script 跳过 draft、按队首维护 auto-merge，并对静态高危路径与 PR 声明自证必复核项执行极窄双轴机械复核闸门（#4622 / PR #4648，校验维护者评论新鲜度与翻红、零队头阻塞、fail-closed，全事件固定检出 `main`）；规范禁止人工 merge/enable/nudge 他人 PR | `.github/workflows/enable-auto-merge.yml`；`.github/workflows/pr-update-branch.yml`；`scripts/ci/pr-automerge-queue.sh`；`scripts/ci/pr_review_gate.py` | partial（队列执行器 + 高危/自证双轴机械闸门）；非轴 1 需复核 PR 漏写声明自证（`合入前复核：必须` / 纯 `单向门` / `review/required`）、GitHub Web UI 在线解冲突（`Resolve conflicts`）、操作者角色限制与单人仓库内 Owner 自身独立复核真实性仍属 structural/residual |
| main 只经 PR、required checks | GitHub branch protection 的 PR 要求、管理员适用与 strict status checks；不是模型记忆或本地 hook | 服务器只读策略核实见下 | enforced（当前服务器配置）；不是对任意未来策略的承诺 |

服务器事实快照（2026-10-01，只读 API）：`required_pull_request_reviews` 已配置，
`enforce_admins=true`，`required_status_checks.strict=true` 且六项绑定 GitHub Actions/CodeQL
来源；禁止 force push，PR bypass allowances 为空，分支 rules API 无额外规则。
**required_approving_review_count=0**：不要求 GitHub approving review，不能把服务器 PR 保护
说成已经机械执行 ADR-0058 的“独立工作面复核→Owner ready”。这一步仍由 Owner 工作流承担。
依据 [GitHub protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
和 [REST review-count 契约](https://docs.github.com/en/rest/branches/branch-protection)；策略变化时须重新
读回，不用真实直推/破坏性操作试探保护。

**原三缺口的归宿**：①语义传导——#3516 以真实低频探针取证；未取得证据为 UNVERIFIED，
不能以文件/结构检查替代（违规的终局仍是收缩差集或记 residual）；
②标准化分诊——降为三步决策树（同上），不建独立协议；③多 Harness 摄取
验证——维持 ADR-0034 附录 A 手工验收矩阵（低频事件按需探针 + 结果固化
进 ADR），连续金丝雀**否决**（负复利 + 为低频事件建常驻设施）。

差集收缩的执行器是 `tools/dev/check_invariant_diff.py`（`invariant-diff`
gate，入 check:pr/check:full + ci.yml lint job）：对 PR 新增行做策展模式
检查，**BLOCK**（违规 exit 1；`--advisory` 为留痕放行模式）。原计划的
advisory 观察期被**全库枚举**替代——差异面 gate 在 main 上 diff 恒空，
观察期收不到样本；枚举实证 3/4 规则零命中、`.dict(` 唯一命中为
`patch.dict`/`monkeypatch.dict` 惯用法（负向后顾豁免），精度可静态验证
即无需等待（2026-09-07 升格，`GATE_TO_CI_ANCHOR` 已改 CI 映射）。

### 7.2 退役归属与出口

无消费者/重复治理面的周审计由既有 [#3534 Unit 4.2](https://github.com/DUElost/stability-test-platform/issues/3534)
单一承接，当前机制尚待该单实施，本文不声明已有自动退役扫描。删除候选须同时核实
Replacement、No Consumers、Exit Satisfied；零引用只是一项证据。历史/Removed 描述
可留档，Living 指针须修正；不复制新 gate registry，也不自动删除兼容面。
G2/G3 在途适配/环境文档的版本叙述与预算历史迁移等待串行收口，仍由 #3516 承载。

## 8. 同日用户裁决记录（审计收口）
| 待决点 | 裁决 |
|--------|------|
| skill 建设 | 先建 1 个低风险试点（测试与环境自检）；高价值部署 SOP 缓行 |
| pr-agent findings 修复闭环 | **已关闭（2026-09-16）**：观察期无真拦截、唯一 security issue 为误报；workflow 下线，S4 改为禁止回潮 |
| 回滚演练 | 下次真实回滚时补记录（runbook §5 新增表格）；连续两次不顺才升级排期 |
| DORA 近似采集 | 暂不建；需要数据时按 synthesis 查询口径现查 |
| skills 防空洞机制（2026-08-27 补充裁决；2026-09-19 修订，#2785；**2026-12-21 退役 HOLLOW 探测链**） | L0 **S7 保留**：SKILL.md frontmatter name==目录名 + description 非空（写坏=对 agent 静默不存在）。**HOLLOW 探测体系已移除（2026-12-21）**：`skill_usage_report.py` / `skill_usage_probe.py`、`type: event` 分型与 S7b 登记复查、`gov-skills` gate、`stp-skill-usage.{service,timer}` 及 `StabilitySkillUsage*` 告警因生产发布目录缺 `.claude/skills/` 长期 `broken=1`、shallow clone 与多 Harness 失真、且 S7b 日历到期在 `check:quick`/CI 制造无关阻塞而整体退役；决策与恢复锚点见 [`2026-12-21-skill-hollow-system-removal.md`](../notes/simplification/2026-12-21-skill-hollow-system-removal.md) | S7 持续生效；HOLLOW 探针与 S7b 已退役 |

## 9. 修订记录

| 日期 | 变更 |
|------|------|
| 2026-12-25 | **更新 §7.1 强制力覆盖图「FIFO / 不由实施者自行启用 auto-merge」行（ADR-0058 v1.9 / #4622 / PR #4648）**：补充已落地的极窄双轴 FIFO 机械复核闸门（`scripts/ci/pr_review_gate.py`，覆盖静态 12 条高危路径/前缀与 PR 声明自证/标签、维护者评论新鲜度与翻红校验、零队头阻塞、fail-closed 及 `enable-auto-merge.yml` 全事件固定检出 `main`），并明确披露选项 A 残余边界——非轴 1 需复核 PR 漏写声明自证（`合入前复核：必须` / 纯 `单向门` / `review/required`）、GitHub Web UI 在线解冲突（`Resolve conflicts`）、操作者角色限制与单人仓库内 Owner 自身独立复核真实性仍属 structural/residual |
| 2026-12-21 | **退役 skill HOLLOW 探测体系与 S7b 分型复查**（保留 L0 S7 frontmatter 校验）：移除 `skill_usage_report.py` / `skill_usage_probe.py`、`gov-skills` gate、`check_skill_type_registry`（S7b）与 `_SKILL_EVENT_TYPE_REGISTRY`、两份 skill 的 `type: event`、`stp-skill-usage.{service,timer}` 与 `StabilitySkillUsage*` 规则/场景。依据：① 生产发布目录无 `.claude/skills/` 且转录路径不匹配，定时探针长期 `broken=1`；② `device-lease-release` 已有 4 次 Claude 强信号、115 天的 `agent-host-onboard` 早已超过 60 天窗口却因 shallow clone 假显示 `23d`，强信号亦漏扫 worktree 与多 Harness；③ S7b `review_by < today` 日历到期在 `check:quick`/CI 阻塞全仓无关 PR。详述见 [`2026-12-21-skill-hollow-system-removal.md`](../notes/simplification/2026-12-21-skill-hollow-system-removal.md) |
| 2026-10-01 | #3516：权威/继承原则成文，S8 实际真身/opt-in 语义校准；退役 checker 指针替换为当前 API/发布检查；覆盖图显式标注凭据读取、共享工作树、FIFO/main 的强制范围与真实触发 UNVERIFIED，周退役仍由 #3534 承接 |
| 2026-08-26 | 初版：L0+护栏+backstop 摘要落地；L1 十二条 case 首轮全绿（两轮校准，教训二条记档） |
| 2026-08-27 | S7 skill frontmatter 校验入 L0（自测 7 条规则全绿）+ skill_usage_report 用量探针上线（HOLLOW=≥14 天零调用，strict 进 check:gov）；常驻瘦身 A/B1 依 RESIDENT_CONTEXT_AUDIT 执行完毕（−31.7%）另行留档 |
| 2026-09-05 | S6 从观测升级为常驻入口行数/字节阻塞预算，新增 S8/S9 限制 CLAUDE import 与根章节，S10 守住新 Agent Note 头部；L1 收敛为 10 条启动契约，领域知识改走按需文档 |
| 2026-09-07 | 新增 S12 ADR 索引一致性门禁（#867 五次复发后的确定性收口），一次性修复 9 处存量漂移（ADR-0002/0009/0011 主表状态、ADR-0032 主表+M7 版本、ADR-0034 头部行+主表+DOC-MAP+M7 版本） |
| 2026-09-07 | §7.1 强制力覆盖图（#855 收口）：11 条硬不变量按运行时强制/gate/结构自证/residual 分类，行为验证层重建被第一原理否决（测量不产生约束力+负复利），差集收缩走差异面检查，residual 走棘轮 |
| 2026-09-07 | 差集收缩执行器落地：`invariant-diff` gate（差异面策展模式，advisory 起步入 check:pr/full；`--strict` 为转 BLOCK 接口） |
| 2026-09-07 | `invariant-diff` 升格 BLOCK：全库枚举替代观察期（差异面 gate 观察期结构性收不到样本）验证精度，`.dict(` 加 patch/monkeypatch 豁免，接入 ci.yml lint job（`GATE_TO_CI_ANCHOR` 改映射）；覆盖图 Pydantic v2/表名单数两行差集闭合 |
| 2026-09-10 | 新增 S13 执行契约版本一致性（#1238 契约分层的收口）：状态行 `Living vX.Y` ↔ 版本记录首项 ↔ 规范附录 ↔ DOC-MAP 行——执行契约不是 ADR、S12 不覆盖，同类漂移已第三次复发；同批 S6 值同步（正文 210 行/24500 + 附录 200 行/20000） |
| 2026-09-12 | S12 增「头部状态行须在场且可解析」（#1524）：键位粗体 `- **状态**：`（执行契约文档形态，归 S13）与表格 `Status` 行都会让取行失败 → 该 ADR 静默退出**全部**索引一致性校验、无任何信号（ADR-0035 / ADR-0022 实测）；同批归一这两篇状态行格式（ADR-0035 键位去粗体、ADR-0022 表格 Status 行改为标准状态行） |
| 2026-09-16 | S12 表格形态收口（#2304）：① 表格 token **锚「版本」列**（三种列布局；无版本列退回 cell 行首 token，ADR-0027 实测 1.1–1.7）——此前 6 篇表格 ADR 的「头部 ↔ 最新版本」比对**结构性休眠**（ADR-0027 例外：它另有单行 `- 版本记录：`）；② 新增**反向检查**「索引面带版本而头部无版本」；③ 同批收口 ADR-0031（头部补 v1.7 + README 主表 v1.5→v1.7 并补 v1.6/v1.7 摘要）。激活后**全库零漂移**（18 篇有版本记录的 ADR 头部与 tip 全部一致，其中最末三行倒序的 ADR-0031 也正确）；S14 集合同步改锚列位（排除 ADR-0030 正文列里的跨 ADR 引用 `2.3`——它既让 tip 假红，又让伪造引用 `ADR-0030 v2.3` 通过） |
| 2026-09-16 | S4 改语义：`pr-agent.yml` 不得存在（advisory review 下线）；§8「findings 修复闭环」观察项关闭 |
| 2026-09-19 | skill 用量探针多源化+分型+接消费方（#2785）：①数据源加 Codex 会话（SKILL.md 被读取命令加载=弱信号，读取≠触发——09-19 逐会话核验读取会话全是认领轮/审查类审计，故仅供删留裁决、不参与判洞）；②HOLLOW 观察窗按 frontmatter `type` 分型（persistent 14d / event 60d），device-lease-release 与 agent-host-onboard 转 event 型保留（09-19 裁决：全 harness 零作业触发证据成立，但低频是场景属性）；③缺数据源自动 skip 退出 0（他机/新站点不得确定性红灯，#825 同源）；④消费方=周级 `stp-skill-usage.{service,timer}`（Mon 09:30，installer 同批安装+enable——探针此前只在 check:gov 手跑，HOLLOW 挂 7 天无人处置=「防建而不用的探针自己建而不用」实测）；gate 命令加 `--self-test` 先行红绿自证 |
