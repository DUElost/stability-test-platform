# Execution Contract 附录（规范组成部分）

- **状态**：规范附录，**与正文同版本演进**（当前 v1.17；A.1 增冷归档两阶段写细则、A.2 增 `docs/notes/` overlap 降噪细则、A.4 承接 v1.16 历史）。正文为 [`execution-contract.md`](execution-contract.md)（语义唯一权威源）；本附录是其**规范组成部分**，承载实现级细则与历史留档。
- **优先级**：本附录与正文冲突时**以正文为准**；本附录只在不与正文冲突的前提下补充细则。方向裁决与理由见 [`ADR-0034`](../../adr/ADR-0034-multi-harness-execution-contract.md)。
- **分层依据**（#1238，2026-09-10 用户裁决）：正文承载**语义面**（术语与数据模型、真值表、transition table、scope 谓词、overlap/查重判定、字段封闭性）——所有 harness 每次执行都要读，受紧预算约束（S6）；本附录承载**实现级细则与历史留档**——按需查阅，不挤占语义面预算。两者混住同一文件时，任何语义增补都要先与细则抢字节（#1232/#1234 实测）。

---

## A.1 Registry 写入协议细则（正文 §2.2 的细则面）

**九步全序（硬约束）**：

```text
flock(registry.lock)
→ read registry.yaml
→ validate          ← schema 校验：必填字段/枚举值/scope 语法（正文 §5），非法即拒绝写入
→ modify
→ write same-dir registry.yaml.tmp
→ fsync(tmp)
→ rename(tmp, registry.yaml)
→ fsync(parent dir)   ← 文件 fsync 不保证 rename 后目录项的崩溃持久性
→ unlock
```

- **异常处置**：`validate` 失败 → 拒写并原样报错（不部分写入）；`fsync`/`rename` 失败 → 释放锁、删除残留 `.tmp`、报错退出（记录保持旧值）；
- **残留 tmp 清理**：任何命令启动时（持锁后）发现无主 `registry.yaml.tmp`（mtime 早于当前进程启动）即删除；
- **损坏恢复**：`registry.yaml` 解析失败时**不自动重建**——重命名为 `registry.yaml.corrupt-<timestamp>` 留证并报错，由人工决定重建（Registry 是声明面，丢了可重 declare，静默清空会伪造「无人工作」）；
- **仅本地 FS 成立，禁止落 NFS/CIFS**（flock 语义与原子 rename 不保证）。
- **显式历史冷归档（`archive`，v1.17）**：工具执行 `archive [--before <N>d] [--dry-run]` 时必须仅迁移满足「持久态 `not in_risk(lifecycle, integration_cache)`（即 `MERGED` 或无开放 PR 的 `ABANDONED`）且最近活动时间早于阈值」的记录，不得迁移任何仍在窗或缺失时间戳的记录，也不得绕过 T6 直接归档 `stale-cache` 的 `PR_OPEN` 记录。实际写入必须在 `registry.lock` 内按两阶段执行：工具必须先以同目录 `.tmp` + `fsync` + `rename` + 父目录 `fsync` 落盘 `registry-archive.yaml`（同名不同内容记录追加 `@archived-<ts>` 后缀防覆盖），确认成功后才可以原子写回移除后的 `registry.yaml`。`--dry-run` 必须严格只读、不得创建冷归档文件。

## A.2 drift 强制随附物豁免清单（正文 §7 的清单面）

仓库纪律要求的强制随附物不参与 scope drift 比对（属流程义务而非执行意图）：

- `docs/notes/` 下的 Agent Note（含本仓库「非平凡变更必须附 Note」要求产生的文件）；
- `.github/workflows/*.yml` 中由 required checks 演进触发的配套改动（属门禁接线，须在 PR 描述中显式提及，豁免仅限 drift 提示、不豁免评审）。

**`docs/notes/` 域 overlap 降噪细则（v1.17）**：工具在计算 `status` / `whoami` 的 `overlap-hint` / `overlap-in` 与 `drift` 的顶层目录聚合时，不得因两条记录各自声明目录级 `docs/notes` / `docs/notes/<cat>`、或各自改动不同具体 Agent Note 文件（或与父目录 `docs` 相交）而告警；仅当两条记录同时指向同一个具体 Note 文件（位于 `docs/notes/` 下且文件名含扩展名）时，工具必须照常输出 overlap 提示。其余非随附物路径一律按正文 §5 比对。

## A.3 P1 启动判据与过渡条款（已满足，历史留档）

**启动判据**（满足其一即启动，v1.1 修订；**三条已全部满足**——工具于 2026-09-07 预置就绪并采用）：

1. **已计划的多 Harness 工作批次启动前**（2026-09-07 用户裁决增补——ADR-0034 的立项背景本就是「即将开展多 Issue 集中修复与新需求开发的多 Harness AI Coding」，工具须**在批次开始前预置就绪**，而非等场景自然发生；原「等撞车」判据把因果倒置）；
2. 连续两周并行 worktree ≥3（数据源 = git worktree 历史/日志统计，与派生视图同源）；
3. 实际发生 ≥2 次跨 Harness 撞车返工。

**过渡条款**（已收口）：`ai_work.py` 就绪并被采用之前，维持 2026-09-04 约定的派生视图用法（`git worktree list` 遍历 + 对 merge-base 取差异）作为现行操作规范——防止「旧规范已废、新工具未启」的空窗。**工具已就绪并被采用**（`repository-workflow.md`：现行操作规范为契约正文协议），派生视图降为 ground truth 交叉验证手段（正文 §5.4）保留。

> 本节的**终态出口**已写明：判据与过渡条款是工具上线前的启动条件，上线后不再构成约束；保留在此仅作历史留档与「为何先建工具」的可追溯性，不参与现行判定。

<a id="a4-变更历史v11v114自正文头部迁出"></a>
<a id="a4-变更历史v11v115自正文头部迁出"></a>

## A.4 变更历史（v1.1–v1.16，自正文头部迁出）

正文头部只保留当前版本；更早版本的明细在此留档：

- **v1.16**：§3.6 落地 M2 云端实施与对称 PR 前检（Owner 裁决见 #3516）。

- **v1.15**：§4 收窄——P2「Harness wrapper 定时 heartbeat → `last_seen` 升格为可靠 liveness」承诺退役（Owner 2026-09-29 裁决，#3516）：不存在所有目标 Harness 都具备的统一生命周期 hook / wrapper 接线点，部分接线只得到混合信号，而 liveness 不参与 risk 判定；`last_seen` 只表示最近一次 Registry 写动作 / 手动 heartbeat 时间，STALE 仅提示久未写；`whoami` / `heartbeat` CLI 保留为手动 / 兼容入口。
- **v1.14**：§3.6 执行模型收窄（ADR-0058 D10，Owner 2026-09-28 裁决）——退役 Mode A/B/C 词汇，生产实施为唯一执行模型；Registry 只登记其协调域内的实施者，协调域外工作面不 declare、其仓库写入以开放 PR 检查与共享元文件串行补可见性；§3.5 改为协调域内 Registry / 协调域外开放 PR 的可见性双通道（事故实录迁附录 A.6）；
- **v1.13**：§3.4 增「空 issue 集必须显性」（advisory `[WARN]`，替代实测被忽略的行尾 hint；#2729，2026-09-18）；
- **v1.12**：**契约分层**——实现级细则与历史留档迁入本附录（A.1 写入协议 / A.2 drift 豁免 / A.3 已满足的启动判据与过渡条款 / A.4 v1.1–v1.8 明细），正文只留语义面；S6 预算随之下调（#1238，2026-09-10 用户裁决）；
- **v1.11**：§2.1 命令清单改以 `--help` 为准；§3.3 增 `update --all`（只刷终态、不刷 `last_seen`）（#1234）；
- **v1.10**：§3.2/§3.3 **integration 缓存失效**（`risk = 真值表 ∧ ¬landed`，fail-safe、不写字段）+ 僵尸候选两类对齐；§5.2 增 derived 归属前提；§3.5/§3.6 决策类判据机械化、模式词汇表与字段封闭性（#1232；2026-09-10 用户裁决）；
- **v1.9**：§3.2 增僵尸候选第二类 `closed-unmerged`——PR CLOSED 未合且未放弃、失联、diff 为空的记录显式提示（仍在风险窗口并占 issue 槽位，唯一出口 `finish --abandon` 只能人工触发，来源 #1147 记录静默占位；2026-09-09 用户裁决）；

- **v1.8**：§3.5 竞争提案可见性与决策实体唯一性——同一 Requirement 可有多个 Proposal Execution，但一个架构主题同一时刻只能有一个权威 Decision Artifact；决策类 Execution 必须显式 `--issue`、落笔前扫开放 PR 的同编号/同主题 ADR（用户 2026-09-09 裁决，来源 #906 的 ADR-0035 双份事故）；
- **v1.7**：§8 并发上限反转——移除「≈2-3 显式上限」，会话数不设上限，瓶颈校准为集成收尾侧、守对象重锚为在窗 Execution 规模与 reconcile 负载（用户 2026-09-08 裁决，ADR-0034 v1.9）。移除经过（原载正文 §8，自正文迁出）：原上限自 2026-09-04 约定未实测继承、被多 Harness 批次 5+ 会话常态超出（含单 Harness 多开），于 v1.7 移除；
- **v1.6**：§1.2 role 缺省归一化——declare 缺省写入 `implementation`（历史空串同义读取不迁移）+ 定义 Role 扩展再开启条件（v1.5 收敛 Revisit 两项闭环，ADR-0034 v1.8）；
- **v1.5**：§1.2 `role` 语义收敛——Role=保留元数据与未来扩展点、默认 `implementation`、Role Runtime 供给降级 deferred（用户 2026-09-08 裁决，ADR-0034 v1.7）；
- **v1.4**：§10 增「实现与契约的先后纪律」——实现不得静默重新定义 Contract 语义（用户 2026-09-08 确认）；
- **v1.3**：§2.1/§3.1/§3.3 增 T9 `resume`——FINISHED→CODING 返工回退（#946）；
- **v1.2**：§1.2 增 `issues` 持久字段、§2.1/§3.4 增 declare 在窗 issue 查重（#978）；
- **v1.1**：§9 启动判据增补「已计划的多 Harness 批次启动前预置就绪」（用户 2026-09-07 裁决）；§1.2 增 `branch` 持久字段；细则一次性自 ADR-0034 §2 迁出（ADR-0034 v1.1）。

## A.5 空 issue 集边界与 #2706 撞车实录（#2729）

**边界**：§3.4 的 issue 集 = 显式 `--issue N` ∪ requirement/branch 名的启发式提取
（`(?<![A-Za-z0-9])(?:issue|fix)(?:[-/_\s]|#)+(\d{1,6})(?![0-9])`）。名字里没有**带标记的数字**时，
该记录的 issue 集为空 ⇒ 它对 §3.4 查重**不可见**——工具不会、也无法从名字推断出没写出来的号。

**实录（2026-09-18，一次真实撞车）**：同一 issue #2706 被两个 harness 各自实现（PR #2708 先合入，
#2709 被 owner 按重复关闭）。两条在窗记录：codebuddy 的 requirement 名为
`fix-ms04 MS-04 的 S3 证据补候选集（#2404 同类：迁移路径发 install.s3.migrate）`、`issues=[]`——
`ms04` 非数字、`#2404` 是母题号，提取结果为**空集**；9 分钟后 claude 的名字含 `fix-2706`，
declare 时与前者无交集、静默通过。

**关键事实（v1.13 的依据）**：该信息**此前已在提示**——issue 集为空时 `[OK]` 行尾会带
`（hint：…在窗查重无输入，建议 --issue N）`（#978 起，`9c5c4446`），而撞车**发生在 hint 在场时**。
故 v1.13 只做两件事：把提示升级为独立 `[WARN]` + 风险措辞；撤掉行尾 hint（同一事实只留一处）。
**不改** §3.4 的判定规则、不动 §3.5 决策类的强制 `--issue`、不引入硬拒绝（纯重构/探索是合法场景）。

## A.6 ADR-0035 双权威事故实录（#906）

2026-09-08（#906 / R02-R01）：同一 Requirement 上两个独立 Execution 各自把结论落成**同一编号 ADR-0035**的两份文件——#1147（当前状态：接受共享 `AGENT_SECRET` + 升级触发）与 #1163/#1170（目标形态：A 每主机凭据 + C 注册质询），两份正文均自称权威。二者并非结论对立，而是**决策层级不同**（当前状态 vs 目标形态）被写进了同一个权威位。第二个 Execution 未声明 issue，§3.4 查重因此静默通过、只剩 hint 级 overlap。用户裁决（2026-09-09）：合并为单一 ADR-0035 并四段化，不保留第二份。由此形成正文 §3.5 的三条纪律（v1.8）；v1.14 起纪律 2 同时是协调域外工作面的唯一查重通道。

## A.7 drift 提示的实测反例（正文 §5.2）

实测反例（为何 drift 提示必须存在；原载正文 §5.2，自正文迁出）：2026-09-04 `docs/drift-sync-*` 声明 `docs`、实际 diff 触及 `backend/` 与 `.github/`——并集 + drift 提示使两个方向都可见。
