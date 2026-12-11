# Agent 退役拆除 SOP 的落点与内容

Status: implemented
Class: process

## Decision

触发事实：2026-12-10，被替换的旧生产主机（`172.21.x.x`）整机改 IP 留作 V2 预演机
（仍为 `172.21.x.x`），Agent 安装与 `.env HOST_ID` 原样保留；12-09 该机重启后
systemd 自启，以在册生产 host 身份每 ~20s 心跳，劫持控制面 host 行的 `boot_id` /
`last_agent_instance_id`。真机 coordinator 被回 `agent_instance_stale` 后 fence 并永久
关闭 `OperationScheduler`（进程内无复位），当晚 16 台设备的 BSL 刷机 Job 全在 init
残留检查 ~1s 内 `init_return_check:not_executed`，进行中 Job 被
`recovery_cleanup_boot_mismatch` 误杀，且 job 215394 被判 FAILED 时刷机子进程仍在
物理执行。控制面在幽灵在线 30+ 小时内零告警。

处置与沉淀：本次拆除序列已在 V2 预演机实跑验证（unit / cron.d / sudoers.d /
`stp-agent-priv` / 安装目录 / stp 挂载与 fstab），将其写入
`docs/operations/installation.md` §4 新增小节「退役拆除」，并在 `agent-host-onboard`
skill 头部加反向链接。规则句强调：主机改作他用前必须完成拆除，只改 IP 不构成拆除。
控制面曾就「身份冲突护栏」立
[#4456](https://github.com/DUElost/stability-test-platform/issues/4456)；Owner 裁定
Agent 变动罕见、代码端护栏价值不足，本事件以文档端解决，该 issue 按不实施关闭，事件
记录本身作为平台侧发现此类问题的先例。

## Alternatives

- **新建 agent-host-retire skill**：拆除是低频、以 checklist 为主的操作，控制面语义已有
  ADR-0038 与 `host-retirement-api` note 承载；新 skill 会稀释触发面，细节仍要回链文档，
  故只补文档 + skill 反链。
- **写 uninstall.sh**：序列短（约 8 条命令）、无参数化需求，脚本维护成本高于收益；频次
  上来再脚本化（见 Revisit）。
- **AGENTS.md 增加硬不变量**：违反「只保留对任何 Requirement 都成立的原则」，不采。

## Verification

- 拆除命令与预期结果逐条来自 2026-12-11 在 V2 预演机（`172.21.x.x`）的实际执行
  （`list-unit-files` / `ls /opt` / `mount` / fstab / nginx 最后请求时间均为清空后复核
  输出）；
- 控制面侧复核：被替换旧生产主机的 `172-21-x-x` host 行回落真机 boot_id/instance，
  幽灵最后请求 09:07:22 后无新增；run 2196 重刷 15 台 SUCCESS，run 2198 正常推进，
  无归还欠账；
- 新写句子按 `docs/development/writing-conventions.md` §2–§5 自查（术语用「退役 / 拆除」，
  避免「下线」歧义；规则句带执行者与强度词；状态步骤带「预期：」；检查步骤给查法）。

## Revisit

- 若退役 / 转岗频次明显上升（如批量换机），把拆除序列脚本化为 `deploy/agent/teardown.sh`
  并让本节改为引用脚本；
- 身份冲突护栏按 Owner 裁定不实施（#4456 关闭）；若再次出现冒充 / 身份翻转事故，可依
  #4456 正文的方案与验收判据重开，届时同步把「拆除后验证」第 9 步的手工 nginx 核对改为
  看告警；
- 交叉链接：`docs/notes/architecture/2026-09-13-host-retirement-api-1801.md`、
  `docs/notes/architecture/2026-09-13-host-retired-heartbeat-1806.md`（控制面侧语义，
  仍有效，不改写）。
