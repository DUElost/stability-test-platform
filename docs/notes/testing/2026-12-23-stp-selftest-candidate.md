# U3 隔离候选显式选版与清单摘要组装

Status: implemented
Class: testing

[需求 #4639](https://github.com/DUElost/stability-test-platform/issues/4639) · [父项 #4525](https://github.com/DUElost/stability-test-platform/issues/4525) · [U3 #4563](https://github.com/DUElost/stability-test-platform/pull/4563) · [U2 #4554](https://github.com/DUElost/stability-test-platform/pull/4554) · [#4582 / #4635](https://github.com/DUElost/stability-test-platform/pull/4635) · [复核依据](https://github.com/DUElost/stability-test-platform/issues/4525#issuecomment-7984401261) · [组装与复验命令](../../../deploy/stp-selftest/README.md)

## Decision

在 U3 候选组装与 U2 打包选择中加入显式版本选择。`lab prepare` 默认仍按生产模板选版；传入 `--selection <JSON>`（包名到版本，例如 [p07-abort.json](../../../deploy/stp-selftest/selections/p07-abort.json) 选择巡检 `1.0.2`、收尾 `1.0.1`）时，只覆盖本轮隔离候选模板已选中的脚本包。选择只写入本轮候选；生产模板、历史登记、已发布包、默认参数、站点目录、存量计划和全局激活流程不变。

`tools/stp_selftest/compat.py` 的 `prepare` 先校验模板步骤与清单一致、所选版本已登记且未退役，再按版本构建全部 10 个包。当前族树与目标版本摘要不符时，只从内容寻址的历史 Git 树重建，并重新核对登记摘要；没有可核验来源、重建失败或摘要不符都明确拒绝，不回退当前源码、不静默换版。当前内建的历史树覆盖 `powercycle_adb_patrol@1.0.1`、`powercycle_adb_finish@1.0.0` 与 `teardown_network@1.0.0`。

U3 组装在候选上下文中同步模板副本的巡检和收尾版本、`catalog.json` 与包目录，并记录 `versions.json`：基础提交 `base`、候选指纹 `candidate`、显式选择 `selection`、解析结果 `selected`、模板/清单/目录/包的完整 SHA-256。候选指纹按基础提交、身份模块、选择值、模板和包摘要规范化计算为 40 位十六进制前缀，供 U4 建单、复用、报告及离线复判识别。U4 继续按模板步骤版本核对计划与预览；复用旧计划选版不符时判失败。

## Alternatives

只在打包函数里替换版本号会留下模板副本、清单目录和计划预览仍指向旧版本的分叉。直接改生产模板或清单会越过隔离边界并影响其他环境。把当前源码打包后标成旧版本号，或遇到旧版来源不足时自动改用最新版本，都会制造不可核验的假一致。采用显式输入、内容寻址历史树和逐项摘要拒绝路径。

## Verification

- 离线与常规运行 `./scripts/project_python.sh scripts/run_pytest.py tests/test_stp_selftest_candidate.py tests/test_stp_selftest_compose.py tests/test_virtual_adb.py -q --tb=short`，64 项通过。新增用例覆盖默认模板选版、只换一项、选择文件格式、模板已选包限制（ONBOARDED 固定归还包不可覆盖）、未登记、未选择包、已退役、内容与摘要不符、包源缺失、不可核验旧版、模板与清单漂移、默认与显式候选重复组装，以及基础提交/候选指纹/完整摘要记录；历史对象不可用或缺少 Compose V2 时相关真实组装用例跳过。
- 实测默认模板与显式新组合均组装 10 个包。巡检 `1.0.2` 摘要 `c8efc280e8b7a07b6108f07650ef88b942ce2b1b19c22074d7ddbf84a2a1fb74`，收尾 `1.0.1` 摘要 `6544d4e6ecdb6a8afac90df21ee537b8362ce3d8e1493e5b61848c08e12e5ab8`；默认模板旧包巡检 `1.0.1` 为 `eece1384a362251e4807948dcb4f5551053888079d58a628c7583542d6735fa3`、收尾 `1.0.0` 为 `08e31bb9990b50f3696b7ba8c926788c1955c43ea9b99e4ab0e1a9d0eadec5eb`，历史 `teardown_network@1.0.0` 为 `56158860d206b8ba9f909644ce494fa0b016083e13b99037e694be812a5b18d3`。生产模板未改动，SHA-256 `7190c91ac13f039aeb8107102c4c17c0076a360ea86bb58ab962aaf92d20a857`；新组合候选模板副本 SHA-256 `e5ede50272fd00b75e35ae69e0870ffe84c766f0de9fa8eeec088c95f1b83987`。
- 用选择文件连续执行两次 `deploy.stp-selftest.lab prepare`，两次 `evidence/versions.json` 逐字段相同，候选指纹与基础提交一致；`validate` 通过 `1x1`、`1x10`、`5x10` 三档 Compose 解析。
- 用 B3 组装的隔离候选运行 U4 1×1 真实 API `proof`（巡检 2 秒、等待 1 秒、确认 5 秒、正常组）：建单、预览与执行通过，`effective=3`，设备 `P1H01D01` 为 `COMPLETED`，无失败或缺证。轮次模板、清单和包目录均指向巡检 `1.0.2` 与收尾 `1.0.1`。另用 U4 计划核对确认旧版本计划在复用校验中报 `step_drift`。
- 正反例：选择未登记版本、未知包名、已退役版本、模板动作或版本漂移、当前源码摘要不符、缺少包源、无法核验的旧版本均在准备阶段拒绝；混合选择只替换一个包时其余包保持默认模板版本。

本轮未修改产品代码、生产模板、已发布包或清单历史条目；没有启动 Compose 服务、容器或现场环境，也没有部署、激活或执行 U5 验收。

## Revisit

[#4554](https://github.com/DUElost/stability-test-platform/pull/4554)、[#4563](https://github.com/DUElost/stability-test-platform/pull/4563) 和 [#4635](https://github.com/DUElost/stability-test-platform/pull/4635) 合入后，按主线基线重新确认 U2/U3 来源与历史树对象，并与 #4637、#4638 在统一候选上按 [#4548](https://github.com/DUElost/stability-test-platform/issues/4548) 复验 P07 与冻结后的五主机序列。若脚本版本或族树再变化，必须登记新的历史树引用并核对完整摘要，不得覆盖既有版本或静默回退。
