# U4 逐 Job 终态审计唯一性与租约归还核对

Status: implemented
Class: testing

[需求 #4637](https://github.com/DUElost/stability-test-platform/issues/4637) · [父项 #4525](https://github.com/DUElost/stability-test-platform/issues/4525) · [基线 #4593](https://github.com/DUElost/stability-test-platform/pull/4593) · [后续 #4619](https://github.com/DUElost/stability-test-platform/pull/4619) / [#4631](https://github.com/DUElost/stability-test-platform/pull/4631) · [复核依据](https://github.com/DUElost/stability-test-platform/issues/4525#issuecomment-7984401261) · [字段与复判方法](../../../tools/stp_selftest/runner/README.md#逐-job-取证和复判)

## Decision

在 #4577 逐 Job 证据之上，对每个要求归还的 Job 检查唯一且同归属的终态审计。归属沿用项目、轮次、PlanRun、Job、设备、主机及实例的完整匹配；`job_terminalized` 的 `after` 必须与平台终态一致，`released=true`、`debt=false`。任何重复终态、终态矛盾、错误归属、明确未释放、转欠账或残留租约转变都判 `FAIL`，不因设备随后重新在线或空闲而改变，也不取最后一条覆盖冲突。最终租约释放、归还欠账及每个归还步骤的状态继续在设备行单列；`returns[].state` 为 `failed`、`debt` 或 `pending` 判失败，缺失或未知判未验证。GPU 和 power-cycle 的解除回读仍为 `unverified` 时只代表逻辑归还，不能当作物理清理已确认。

新格式缺少终态审计、释放字段、欠账字段或整段 `diagnostics` 时判 `UNVERIFIED`；已证实的错误与缺证并存时仍判 `FAIL`。旧版宽松路径改为正面识别 #4577 之前的显式预览特征，包含 `confirmed` 及 `test_times`、`setup_times`/`patrol_times` 或 `init_test_times`/`patrol_test_times`，并且没有新格式标记、逐 Job 采样和巡检间隔。新版轮次在索引条目及轮次文件写入 `audit_schema=1`，版本不符或缺失标记未验证。旧归档不因缺诊断而自动退回宽松路径，历史 144/138、150/145、10/5、2/1 保留失败，历史 1/1 对照仍按原证据范围复判。

在线投放与离线复判共用同一判定函数。在线路径固定使用已准入清单的项目身份，离线路径使用索引清单的项目身份，不采信诊断记录自报的项目名。逐设备结果、整轮结论和是否继续投放使用同一份证据；任一非 `PASS` 即阻止后续投放。改动限定在 `tools/stp_selftest/runner/` 的取证、判定、报告和投放器以及对应测试、说明，不修改 STP 归还服务、业务 API、数据库、Agent、专项脚本、模拟器或原始证据。

## Alternatives

只读取末条终态审计会把同一 Job 的重复或相反终态折叠成通过，设备当前空闲也不能证明是哪一个 Job 正确释放了租约。把归还欠账只放在设备行会漏掉终态审计本身记录的 `debt` 和 `released`。缺少 `diagnostics` 时退回旧版宽松路径会让删除证据变成通过；而把缺证一律判 `FAIL` 会破坏旧版格式的可读性和历史缺证的 `UNVERIFIED` 语义。在线判定沿用诊断记录自报的项目身份，会在伪造或错配诊断上失去已准入身份的护栏。因此采用唯一审计、显式旧格式、失败优先和统一判定，并保留缺证与错误两类独立结论。

## Verification

### 回归与组合验证

在基线 `ee78e699b` 建立独立工作树，断网运行：

```bash
./scripts/project_python.sh -B scripts/run_pytest.py \
  tests/test_stp_selftest_evidence.py tests/test_stp_selftest_runner.py \
  tests/test_stp_selftest_terminal_audit.py tests/test_inner_import_ratchet.py \
  -q -p no:cacheprovider --tb=short
```

- 基线加本改动：113 项通过。新增用例覆盖普通轮与指定故障轮下的重复终态、`released=false`、`debt=true`、状态矛盾、Job/实例错归属、缺字段、空值和整段诊断缺失；覆盖租约残留、归还欠账或坏状态与缺证并存仍失败；覆盖旧格式正面识别、去除诊断后不回退、在线和离线结果逐字段一致、连续两次复判字节一致，以及冲突或缺证阻止下一槽位投放。改动文件 `ruff check`、`git diff --check` 和文档相对链接检查通过。
- 按 PR 前置基线运行 `STP_GATE_BASE_REF=ee78e699b ./scripts/project_python.sh scripts/run_gates.py check:quick`，19 项通过。默认以 `origin/main` 比较时，主线新增的 Scan-Result-GT 2.1.1/2.1.2 等条目在基线分支尚不存在，触发 `tool-manifest`；本改动未修改清单。
- 临时组合 #4619 `db0e34842` 加本改动：150 项通过；临时组合 #4631 `d656e00a0` 加本改动：191 项通过。组合仅用于验证，未改动下游分支。

下游同步清单（#4619、#4631 变基或合并后必须处理）：

1. `judge.py` 的 `verdict`：保留 `validate_timing(cfg, record, issues)`，删除重复的 `explain(...)` 行（本改动已把 `explain` 提前到判定入口）。
2. `tests/test_stp_selftest_runner.py` 的 `timed_sample`：在返回前调用 `add_terminal_audits(manifest, data)`，为新的计时夹具补齐新格式诊断。
3. `tests/test_stp_selftest_terminal_audit.py` 的 `test_campaign_stops_before_the_next_slot`：下游场景带 `Timing` 时，用 `Scenario.model_validate` 构造带 `diagnostic` 计时、`rounds=2` 和 `max_stall_s=45` 的配置，保持原断言不变。

### 真实归档复判

对 6 份本地脱敏归档先校验 `SHA256SUMS`，再在只有回环接口的 bubblewrap 命名空间内用对应组合各复判两次。退出码、JSON、Markdown 摘要逐次一致，全部场景的状态与既有核对记录相同：

| 归档 | ZIP SHA-256 | 场景 / 轮次 | 状态分布 | 说明 |
| --- | --- | ---: | --- | --- |
| #4577 | `8b9d6ac2fd182ba32bbbcfe72959e7ed406ff0c7ed165b024e62493e2b5f0e99` | 3 / 3 | 0 / 3 / 0 | 144/138、150/145 与 10/5 保持失败 |
| #4578 | `dc56442a73e5ce57a9bd37871bad0e040c383fb5709d8a46b55e858b748d93e2` | 8 / 12 | 4 / 4 / 0 | 含 2 轮旧版格式 |
| #4579 | `edde8591d148f988009c27536db1c935ad386ed6f6e6cf91afcf3fded0f1dbce` | 10 / 11 | 8 / 2 / 0 | 全部为新格式 |
| #4580 | `eba8a75a8b1eb8934484b58bf404dd56c833b6a448bbecef68908799faefe973` | 6 / 8 | 5 / 0 / 1 | `diagnostic` 仍为 `recovery_not_observed` |
| #4581 | `d29c85807eff377611f1e0eb4d1a5c8f7ad882c899e8f4a81dabc7dcd9187914` | 8 / 8 | 4 / 4 / 0 | 10/5、2/1 失败，1/1 对照及再认领通过 |
| #4582 | `5abe4b696b2be35ae7224abdd36178590d705fcbf86788a83766afcf083c08c9` | 6 / 6 | 6 / 0 / 0 | 24 个 Job 全部通过 |
| #4570 U4 | `4cf77ca526c4b9e1f951569ee67a4dbdefbad836b800d05603c0c422287f0aaa` | 32 / 37 | 24 / 6 / 2 | 旧版 32 份全部按原结论复判 |

前六份归档中，新格式轮次与旧版轮次的识别结果与是否内嵌 `diagnostics` 完全一致，没有旧版带诊断或新版缺诊断的错分。

#4580 的 `fleet`、`fleet/next-01`、`fleet/next-02` 四轮共 200 个 Job 逐项核对，全部只有一条终态审计、`released=true`、`debt=false`、最终无活动租约且无失败或缺证。#4582 的六轮共 24 个 Job 同样全部通过；中止 Job 保持 `ABORTED`，有效次数与再认领结果不变。

### 单条件反例

在真实成功样本的副本上每次只改一个条件并重算副本索引摘要，分别对普通轮（#4579 `combined`）、指定故障轮（#4580 `fleet/next-01`）和再认领轮（#4582 `ten/reclaim`）验证，三类结果一致：

| 条件 | 退出码 | 结论 |
| --- | ---: | --- |
| 追加第二条终态审计 | 1 | `FAIL`，`duplicate_terminal_audit` |
| 单独设 `released=false` / `debt=true` | 1 | `FAIL`，`terminal_not_released` / `terminal_debt` |
| 终态 `after` 与平台不符 | 1 | `FAIL`，`terminal_audit_contradiction` |
| 事件 Job 或诊断归属改为其他值 | 1 | `FAIL`，`foreign_diagnostic_job` |
| 残留活动租约 / 归还状态为 `debt` | 1 | `FAIL`，`lease_retained` / `return_debt` |
| 删除终态事件 | 2 | `UNVERIFIED`，`terminal_audit` |
| 删除或置空 `released` / `debt` | 2 | `UNVERIFIED`，对应字段缺失 |
| 删除整段 `diagnostics` | 2 | `UNVERIFIED`，`job_diagnostics` 与 `terminal_audit` |
| 删除诊断且残留租约 | 1 | `FAIL`，保留缺证项，失败优先 |

原始证据未修改；所有反例只用于验证判定器。本轮没有连接预演机、启动现场环境或部署，物理清理回读、真实硬件与 U5 现场验收仍未验证。

## Revisit

[#4638](https://github.com/DUElost/stability-test-platform/issues/4638) 的中止来源、再认领准入和离线复判应复用本单的公共结论；[#4619](https://github.com/DUElost/stability-test-platform/pull/4619) 与 [#4631](https://github.com/DUElost/stability-test-platform/pull/4631) 变基后按上述清单同步冲突和夹具，再取得面向 main 的必需检查。若平台增加或调整终态审计字段、归还状态或格式版本，需同步 `Signal`、`audit_schema` 与旧版正面识别测试。U5 仍以最终统一候选和现场清单另行验收。
