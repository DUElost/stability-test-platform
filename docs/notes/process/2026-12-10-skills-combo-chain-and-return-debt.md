# 稳测开跑与归还欠账 Skill 沉淀（组合链 / force abort）

Status: implemented
Class: process

## Decision

把 P535 组合链战役中可复用的操作纪律写回两份 SOP Skill，不新建独立 Skill、不写入战役
特有 run/host/APK 路径：

1. `.claude/skills/stability-plan-launch/SKILL.md`
   - Owner 要求同设备多段稳测时，执行者必须用 `Plan.next_plan_id` 同池串行组合链，不得拆成
     互斥设备池并行；
   - 含装包链路时，派发池必须落在装包成功宇宙 ∩ 空闲 `ONLINE`；单主机成批空 `adb install`
     输出按设备/USB 通道分诊；
   - 冒烟与放量后必须用 Job `step_traces` 核对 `sync_device_time` 与 `log_prepare`（AEE）；
   - 开跑前若存在「归还欠账」，先走 `device-lease-release` 分流。
2. `.claude/skills/device-lease-release/SKILL.md`
   - 紧急释放 `JOB` 租约与 return-override 清「归还欠账」分流；
   - `force=true` 且足迹已立、未进 teardown 时 `disarm=not_executed`→欠账为 ADR-0061/0065
     契约预期；
   - UI 默认普通 abort；force 入口仅在 `finishing` 场景出现；主测期 force 通常走 API。

影响面：仅 SOP Skill 与本 note；不改控制面/Agent 代码或现行 ADR 正文。

## Alternatives

1. 新建「组合链开跑」独立 Skill：与 `stability-plan-launch` 触发面重叠，增加路由分叉；放弃。
2. 只改对话记忆、不改仓库 Skill：下次战役无法稳定触发；放弃。
3. 把 force→欠账写成「缺陷待修」：与 ADR-0065 D2.13–17 / ADR-0061 矛盾；放弃。

## Verification

- 人工通读两份 Skill：组合链警告在派发步骤之前；欠账放行指向
  `docs/operations/powercycle-chain-disarm-runbook.md` 设备归还排障；
- 写作约定自查（仅改动句）：推荐名与限定语、必须/不得/建议/可以、SOP 一步一动作与警告前置；
- 本 PR 为文档/SOP，不跑业务 pytest；合入前跑匹配门禁 `check:quick`（若环境可用）。

## Revisit

- 若 UI 在非 `finishing` 主测态也开放 force 入口，须同步改 `device-lease-release` 中
  「UI vs API」表述；
- 若装包成功宇宙有一等 API 字段，可把 Skill 中「从 jobs 汇总 COMPLETED」改为该字段。
