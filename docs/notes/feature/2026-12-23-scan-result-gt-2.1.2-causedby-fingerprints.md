# 登记 Scan-Result-GT 2.1.2：ANR/JE/NE/SWT/KE CausedBy 指纹与去重规则 v2

Status: implemented
Class: feature

## Decision

登记并发布外部工具包 `Scan-Result-GT@2.1.2`（append-only），对应 automation-toolkit 合入
PR #50（merge `35ec69ccd51dd8ab41615797576bf1f771fe7ad2`）与版本提升 PR #51
（merge `acaec1b7a7ee5334fdac0c1688bc7b3a4690d888`），tag
`scan-result-gt/v2.1.2`（源码提交 `acaec1b7a7ee5334fdac0c1688bc7b3a4690d888`）。

本版本调整展锐问题去重与各类型 `CausedBy` 提取：

- **通用前置键**：`RULE_VERSION` 由 `1` 升至 `2`，前置键统一为
  `ExpClass + ExpType + Package`；缺省 `ExpType` 视为空子类型，不做跨类型兼容归并。
- **ANR**：规范化 `Subject/Reason/am_anr`（InputDispatch/Broadcast 去动态 token、坐标、flag），
  补充 `activity`/`root` 生命周期字段（事件包 `DUMPSYS_ACTIVITY`，half ANR 无 dump 时回退
  同设备同时间戳配对 Jank 包）；弱锚点 half ANR 不再仅靠 main 栈顶帧或通用线程池误并。
- **JE**：异常行后首个 `at ...` 栈顶帧进入 `CausedBy`（`| at=`），兼容自定义异常类名与
  logcat 前缀；带帧时按清洗后的异常行+栈顶帧精确指纹。
- **NE**：`backtrace:` 后首条合法 `#NN pc` 帧提取，跨空行；指纹由仅 `pc` 改为
  `pc + 库 basename + 符号名`。
- **SWT**：优先取具体 `Blocked in` 阻塞详情（避免泛化 `WATCHDOG KILLING` 头行遮蔽），
  附带阻塞线程首个 Java/native 栈顶帧；ylog 关联补充 `Blocked in` 后栈帧上下文。
- **KE**：优先具体 `Kernel panic - not syncing:` 原因行，附带 `Call trace`/`PC is at` 等
  内核栈顶帧（去绝对地址保留符号/偏移/模块）；`killed by signal <N>` 附标准 SIG 符号名
  （如 `9 (SIGKILL)`），避免 dedup 去数字后信号号丢失；ylog 关联补充 panic 后栈帧。

登记产物：`/mnt/stp-aee/packages/Scan-Result-GT/2.1.2.tar.gz`
（`package_sha256` = `965e15f7aea9a6ec45f2d7d469ce895caa22ba4fdf5824c2234ecac1729c9035`，
`file_count=20`，`bytes=61777`），并在 `tool_manifest.json` 追加
`Scan-Result-GT@2.1.2`（`kind=tool`、`python=null`、`script=scan_result.py`、
`retired=false`）；站点 `packages/manifest.json` 已由 `package_tool_asset.py` 派生同步。

## Alternatives

- **保留旧键兼容放行**：否决。标准 15 列 `*_org.xls` 本就包含 `ExpType`；缺省空类型按空子类型
  严格比较即可，旧键交叉放行会重新引入跨 `ExpType` 误并。
- **只改扫描源码不发布新包/不更新配置**：否决。Agent 使用站点已发布 tar.gz 与 manifest；
  必须发布登记并切换 `STP_*_UNISOC_SCAN_RESULT_PACKAGE_REF` 才会生效。
- **用相似度兜底带栈顶帧的 CausedBy**：否决。公共异常/阻塞前缀会稀释差异导致误并，改用
  结构化 `| at=` 指纹；无帧旧日志仍保持原有相似度语义。

## Verification

- automation-toolkit：`python -m pytest test/ -q --cov=modules --cov-report=term-missing`
  → `108 passed`，语句覆盖率 `81%`；PR #50/#51 CI checks 通过。
- 88 条样本回放（86 个有效问题包）：去重 `86 -> 12` 组；40 条 settings Half ANR 拆为
  23（VPN）/ 3（DataUsage）/ 8（Subsettings+Homepage）/ 6（Subsettings+NetworkProvider），
  与 Jank 四组一致；其余 JE 2 组、media ANR 3 条 1 组、system_app_anr 1 条 1 组保持稳定。
- 发布产物：`release.json` 中 `version=2.1.2`、`version_string=V2.1.2_20261223`、
  `git_commit=acaec1b...`、`git_dirty=false`；站点包 sha256 与 `tool_manifest.json` 登记一致。
- 门禁：`check_tool_manifest.py --self-test`、`--base origin/main`、`check_script_packages.py` 均通过。

## Revisit

- 待控制面配置切换到 2.1.2 并完成 Agent 热更新/真机回归后，复核 `-match_issues` 通过
  `ExpType` 隔离且报表分组符合上述预期；若 `fix/scan-membership-exp-type` 未同步部署，
  `-match_issues` 仍会以空类型运行，需一并跟进。
- 现有旧事件包缺 `DUMPSYS_ACTIVITY` 或栈帧时保留弱兜底；后续如采集端补采页面/栈信息，
  再评估新版本等级字段。
