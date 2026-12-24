# U4 P07 普通中止来源、快照与再认领联合判定

Status: implemented
Class: testing

[需求 #4638](https://github.com/DUElost/stability-test-platform/issues/4638) · [父项 #4525](https://github.com/DUElost/stability-test-platform/issues/4525) · [P07 判定 #4581](2026-12-23-stp-selftest-p07.md) · [公共归还结论 #4637](2026-12-23-stp-selftest-terminal-audit.md) · [复核依据](https://github.com/DUElost/stability-test-platform/issues/4525#issuecomment-7984401261) · [字段与命令](../../../tools/stp_selftest/runner/README.md#p07-普通中止与原设备再认领)

## Decision

在 [#4637](https://github.com/DUElost/stability-test-platform/issues/4637) 的逐 Job 证据、终态审计和归还结论之上，统一普通中止来源、请求前确认快照与再认领的判定。普通中止轮中每个 `ABORTED` Job 都必须来自本轮普通控制：来源为失租、换主、强制中止、非本次中止的 `ABORT_LOCAL`、`CLEANUP`、`lease_invalid`、非 `abort` 的收尾或终态原因，或 Agent 控制日志没有本轮 `requested=true` 时判 `FAIL`，回执和后续再认领成功不消除原失败。来源不明或只有其余缺证时为 `UNVERIFIED`；已证实的错误优先。

含 `abort_request` 或内嵌 `diagnostics` 的新版中止轮必须保存整段及逐设备的请求前确认快照。整段或单个设备快照缺失、置空、请求/回执/控制/收尾时钟不可比时判 `UNVERIFIED`；不退回旧版宽松路径。旧版样本仍按原证据范围复判，历史 1/1 对照不需要新增快照。已证实的确认回退、前缀丢失、错误归属、重复确认或已证实停止后新发令继续判 `FAIL`；回执后就绪本身不推断停止后发令。

再认领前保护、`proof --reclaim` 的执行决策、单轮报告、`replay` 和 `replay --reclaim` 使用同一份判定结果。`reclaim.can_reclaim` 额外要求每个 Job 有唯一终态审计、普通中止来源、已释放且无欠账、无活动租约；`check_reclaim` 另核对同一候选、清单、计划、主机实例、设备 ID、序列号、连续启动标识、新 PlanRun、Job 和结果文件。后续轮自身的归还审计沿用 #4637，前一轮失败或缺失不得被后续通过覆盖。现场 `run` 不增加失败后自动续投权限。

改动限定在 U4 的 `tools/stp_selftest/runner/`（`abort.py`、`reclaim.py` 及说明）和对应测试、说明；不修改产品、中止协议、包版本、原始失败样本或时间预算。

## Alternatives

只在 `reclaim.can_reclaim` 检查来源会留下单轮报告、普通 `replay` 和 `replay --reclaim` 各自放行的缺口，因此来源和快照检查必须进入单轮判定，再被再认领保护与联合报告共同消费。用“是否缺 `diagnostics`”判断新旧格式会让旧版 1/1 对照失去兼容或让新版删除证据退回宽松路径；改用显式 `abort_request`/`diagnostics` 标记，与 #4637 的终态判定保持同一证据边界。把缺快照一律判失败会混淆缺证与已证实的矛盾，因此只判未验证并保留其他失败。

## Verification

### 回归与组合

在 #4631（`d656e00a0`）之上汇合 #4637 提交与组合夹具修正后断网运行：

```bash
./scripts/project_python.sh -B scripts/run_pytest.py tests/test_stp_selftest_*.py \
  tests/test_inner_import_ratchet.py -q -p no:cacheprovider --tb=short
```

213 项通过。新增用例覆盖失租、换主、强制中止、非本次 `ABORT_LOCAL`、`CLEANUP`、`lease_invalid`、非中止收尾/终态原因和控制未受理；整段/单设备/空/空值快照；旧版无快照兼容；`can_reclaim`、单轮、`replay --reclaim` 和 `proof.verify_reclaim` 的结论与原因一致；后续轮候选和租约核对；再认领输入的候选/清单校验冲突判失败而不降级为缺证。原有 10/5、2/1、1/1 断言、时钟、前缀、重复和停止后发令用例保持通过。改动文件 `ruff check`、`git diff --check` 和文档相对链接检查通过。按本分支前置基线 `STP_GATE_BASE_REF=d656e00a0` 运行 `check:quick`，19 项通过；未配置数据库连接，schema 对齐探针跳过。

### 真实归档复判

对本地脱敏归档校验 `SHA256SUMS` 后，在只有回环接口的 bubblewrap 命名空间内用本分支各复判两次；退出码、JSON、Markdown 摘要逐次一致，状态与既有记录相同：

| 归档 | 场景 / 轮次 | 状态分布 | 本次关注 |
| --- | ---: | --- | --- |
| #4581 `stp-4581-p07.zip` | 8 / 8 | 4 / 4 / 0 | `old/ten` 10/5、`old/single` 2/1 仍 FAIL；`old/confirmed` 1/1 及再认领 PASS；`live/next-01` 10/5 FAIL |
| #4582 `stp-4582-p07.zip` | 6 / 6 | 6 / 0 / 0 | `ten`/`two`/`one` 为 10/10、2/2、1/1，保持 ABORTED、INCOMPLETE 和唯一终态释放；再认领分别 30/30、3/3、3/3 |
| #4577 `stp-u4-4577-replay.zip` | 3 / 3 | 0 / 3 / 0 | 历史失败保持 |
| #4578 `stp-4578-recovery.zip` | 8 / 12 | 4 / 4 / 0 | 历史恢复样本保持 |
| #4579 `stp-4579-cache.zip` | 10 / 11 | 8 / 2 / 0 | 历史缓存样本保持 |
| #4580 `stp-4580-timing.zip` | 6 / 8 | 5 / 0 / 1 | 诊断组仍为未观测恢复链 |
| #4570 `stp-u4-evidence.zip` | 32 / 37 | 24 / 6 / 2 | 旧版 32 份按原结论复判 |

### 单条件反例

在 #4582 `ten` 与 `ten/reclaim` 副本上每次只改一个条件并重算副本摘要，交叉核对单轮 `summarize`、`can_reclaim`、普通 `replay` 与 `replay --reclaim` 顶层结论：

| 条件 | 单轮与前两者 | 退出码 |
| --- | --- | ---: |
| 原样样本 | PASS，可再认领 | 0 |
| 终态原因改为 `lease_lost` / `device_lease_not_held` | FAIL，`abort_source_conflict`，`can_reclaim=false` | 1 |
| 加入 `ABORT_LOCAL` 或 `CLEANUP`；控制 `requested=false` | FAIL，`abort_source_conflict` | 1 |
| 删除整段快照或单设备快照 | UNVERIFIED，`abort_snapshot_missing`，`can_reclaim=false` | 2 |
| 快照 Job/序列号错误、确认回退、前缀丢失 | FAIL，保留原有对应原因 | 1 |
| 强制中止（`force=true`） | FAIL，`force_abort` | 1 |
| 缺失请求或收尾事件 | UNVERIFIED，对应时钟/来源缺口 | 2 |
| 再认领副本候选或清单校验矛盾 | FAIL，保留对应 `candidate_mismatch` / `foreign_manifest` | 1 |

`proof.verify_reclaim` 在来源冲突和缺快照样本上不再投放后续轮；`replay --reclaim` 顶层保留原先失败或缺失的原因，后续轮自身的 PASS 只作为独立结果列在 `reclaim` 中，不覆盖第一轮判定。单轮通过仍不代表已验证再认领。

未修改产品、发布脚本或原始证据；没有连接预演机、启动现场环境或部署，物理清理回读、现场 `run` 与 U5 验收仍未验证。

## Revisit

[B3 #4639](https://github.com/DUElost/stability-test-platform/issues/4639) 完成隔离候选选版后，B1、B2、B3 须在统一候选上按 [#4548](https://github.com/DUElost/stability-test-platform/issues/4548) 复验 P07 和冻结后的五主机序列。若控制面中止协议、Agent 控制日志或收尾原因变化，需同步更新 `diagnostics.py`、`abort.py` 与来源反例；历史 10/5、2/1 和 1/1 对照继续保留。
