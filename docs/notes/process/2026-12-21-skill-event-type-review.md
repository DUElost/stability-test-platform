# 两条 event skill 复查期到期后的保留裁决

Status: implemented
Class: process

## Decision

S7b 登记的 `agent-host-onboard` 与 `device-lease-release` 复查期在 2026-12-20
到期。2026-12-21 按
[`docs/notes/bug-fix/2026-09-20-skill-type-registry-2864.md`](../bug-fix/2026-09-20-skill-type-registry-2864.md)
Revisit 重新裁决，结论是两条都保留 `type: event`，复查期续到 **2027-03-21**
（自复查日起 +90 天，与 2026-09-19 初裁同一节奏）。

裁决依据（2026-12-21 本机 `skill_usage_report.py` 与仓库事实）：

| skill | 分型 | 出生窗 | Claude 强信号 | Codex 弱信号 | 仓库维护 |
|---|---|---|---|---|---|
| `agent-host-onboard` | event | 23d（&lt; 60d，未 HOLLOW） | 0 次，从未 | 0 会话 | SKILL.md 最近提交 2026-12-11 |
| `device-lease-release` | event | 23d | 4 次，最近 2026-12-08 | 1 会话，最近 2026-12-14 | SKILL.md 最近提交 2026-12-10 |

两条 description 仍只覆盖低频事件：扩容 / 替换故障机 / 批量上线，以及租约异常 /
紧急释放 / 归还欠账。`device-lease-release` 在近窗有真实 Claude Skill 调用，
且仍被 `stability-plan-launch`、`diagnose-device-stall` 与开跑 SOP 引用。
`agent-host-onboard` 近窗零强信号，但这正是扩容场景的低频属性；09-19 初裁
「低频是场景属性，不是废弃证据」仍然成立。onboard 仍是新 host 从裸机到
ONLINE 的现行 SOP，12-11 退役拆除 SOP 还为它补了反链。

不改 `persistent`：event 观察窗是 60 天；onboard 若改 persistent，会因
出生窗 23d ≥ 14d 且强信号 0 次立即 HOLLOW，把场景低频误判成空洞。
不删除：两条都还有独立 SOP 职责，近窗也没有被其他 skill 完整替代。

登记表 `_SKILL_EVENT_TYPE_REGISTRY` 同步更新批准依据与复查期。frontmatter
`type: event` 保持不变。历史 note
[`2026-09-20-skill-type-registry-2864.md`](../bug-fix/2026-09-20-skill-type-registry-2864.md)
与治理设计 §8 的 09-19 原文不改写。

周级 `stp-skill-usage` 探针本轮 journal 无条目，不影响本裁决：本机手跑
`skill_usage_report.py` 已给出两条的分型、出生窗和调用计数。五条无关
persistent skill 的 HOLLOW 不在本复查范围。

## Alternatives

- **只把复查期往后改、不重写依据**：否决——门禁红灯要求的是重新裁决，不是
  静默续期；登记表依据必须能对上本次证据。
- **把 `agent-host-onboard` 改回 `persistent`**：否决——会立即按 14 天窗
  判 HOLLOW，与「扩容才触发」的 description 冲突。
- **删除零调用的 onboard**：否决——零调用只证明近窗没有扩容事件；SOP 仍在
  维护，且 60 天 event 窗尚未走完。
- **等 `stp-skill-usage.timer` 恢复后再裁决**：否决——S7b 已在 2026-12-21
  把全库 lint 打红；手跑用量报告足够完成本次 keep / 改型 / 删除判断。

## Verification

- `scripts/project_python.sh tools/dev/skill_usage_report.py`：两条均为
  `event`，onboard Claude 0 / Codex 0，lease-release Claude 4（2026-12-08）
  / Codex 1（2026-12-14），均未标 HOLLOW。
- `tools/dev/check_governance_surface.py --self-test` → OK。续期后原夹具
  `today="2027-01-01"` 不再晚于新复查期，过期样例改为登记表最晚复查期 +1 天。
- `--check` 与 `--check --base origin/main` → OK。
- 反向：`today=2027-03-22` 时两条均报「复查期已过」；`today=2026-12-21` 在期。
- `scripts/run_pytest.py tests/test_skill_type_registry.py -q` → 4 passed。
- `ruff check` 门禁脚本 → All checks passed。
- `tools/dev/check-internal-ip-leak.py` → 通过。
- `check:quick` 除 `schema-at-head` 外 18 项通过。`schema-at-head` 在本机红，
  原因是 origin/main 代码 head 超前生产库 alembic_version；本复查未对生产库
  跑迁移，该项记 pending。

## Revisit

- **2027-03-21 复查期再到期**：门禁会再次红灯，届时按当时用量重裁，不得绕过。
- **`agent-host-onboard` 出生窗满 60 天仍零 Claude 强信号**：用量探针会按
  event 窗标 HOLLOW。那是判洞信号，不是自动删 skill；先核对本窗是否真有扩容 /
  换机事件，再决定修 description、改型或删除。
- **`stp-skill-usage` 探针 journal 持续为空**：与本次 S7b 续期分开排查，避免
  周消费方再次变成「建而不用」。
