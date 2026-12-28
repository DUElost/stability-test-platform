# 登记 Scan-Result-GT 2.1.3：ANR 展开 dump 日志原因与 JE 帧指纹前缀归一

Status: implemented
Class: feature

## Decision

登记并发布外部工具包 `Scan-Result-GT@2.1.3`（append-only），对应 automation-toolkit 合入
PR #52（merge `e941296ea26f70202046378f58a3d41c2f4e3b5c`），tag
`scan-result-gt/v2.1.3`（源码提交 `e941296ea26f70202046378f58a3d41c2f4e3b5c`）。

本版本修复 P525 DDR 汇总复核中确认的两处提取/归并缺陷：

- **ANR 原因读取兼容展开 dump 日志**：`extract_caused_by("ANR")` 的原因兜底由只读精确名
  `SYS_ANDROID_LOG` 改为 `SYS_ANDROID_LOG` 优先、缺失时读取 `SYS_ANDROID_LOG_L`（展锐
  uniview 展开 dump 目录里的 Android 日志名）；ANR 子类型检测同步复用该读取。修复有完整
  `DUMPSYS_ACTIVITY`/`SYS_ANDROID_LOG_L` 现场却落入“未获取到详细信息格式”随机占位的问题。
- **JE 帧指纹忽略 `Caused by:` 前缀**：带 `| at=` 的 JE `CausedBy` 比较时先剥离异常行可选的
  `Caused by:` 前缀再清洗比对，使同一异常（如 launcher3 OOM）来自顶层异常行或 `Caused by:`
  行且栈顶帧相同时归并；`RULE_VERSION` 由 `2` 升至 `3`。

登记产物：`/mnt/stp-aee/packages/Scan-Result-GT/2.1.3.tar.gz`
（`package_sha256` = `5b3eaa2fd9ae6efbe5773a1ac9c83088d7f0548b85b395c55b3fb201c42a6646`，
`file_count=20`，`bytes=62166`），并在 `tool_manifest.json` 追加
`Scan-Result-GT@2.1.3`（`kind=tool`、`python=null`、`script=scan_result.py`、
`retired=false`）；站点 `packages/manifest.json` 已由 `package_tool_asset.py` 派生同步。

## Alternatives

- **只改本地发布目录不升版本/不登记**：否决。ADR-0051 规定已发布发布单元不可原地修改，
  改树必须登记新版本；否则后续 Agent/复跑会继续拉 2.1.2 的旧行为。
- **在 JE 提取阶段剥掉 `Caused by:` 前缀而非在指纹比较阶段归一**：否决。2.1.2 已归档的
  中心报告与历史 `*_org.xls` 仍带前缀，只在提取阶段删除会继续把新旧数据拆组；在指纹比较
  处忽略前缀可兼容存量与新增数据。
- **按 `SYS_ANDROID_LOG*` 通配读取日志**：否决。只白名单 `SYS_ANDROID_LOG` /
  `SYS_ANDROID_LOG_L`，避免误读同目录无关文件或未来未知产物。

## Verification

- automation-toolkit：`python -m pytest test/ -q` → `110 passed`；PR #52 CI checks 通过。
- 发布产物：`release.json` 中 `version=2.1.3`、`version_string=V2.1.3_20261223`、
  `git_commit=e941296...`、`git_dirty=false`、`files_sha256=19`；站点包 sha256 与
  `tool_manifest.json` 登记一致。
- P525 DDR 数据回放（1744 事件，2.1.3 重跑 ANR 原始包 15 条与 `-merge_files_list`）：
  问题组 `57 → 54`（A 11 / B 11 / C 14 / D 18）；3 条有 dump 现场的 ANR 占位恢复为
  `Input dispatching timed out (Application does not have a focused window). | activity=com.android.settings/.Settings`
  并合并为 1 组（D 20→18）；C 物料 1 对 `Caused by:` 前缀拆分组归并（C 15→14）；
  剩余 4 条 ANR 占位原包确认无 ANR 明细（3 条仅元数据、1 条仅有无关时间窗 ylog）。
  完整性校验：行分区无丢行/重复，`ΣCount=1744`，组内归一化内容一致，无跨组同指纹。
- 门禁：`check_tool_manifest.py --self-test`、`--base origin/main`、
  `check_script_packages.py` 均通过。

## Revisit

- 控制面配置 `STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF` / `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF`
  仍指向 `Scan-Result-GT/2.1.2`；如需 Agent 侧后续扫描也采用 2.1.3，需切换配置并执行热更新
  后的新扫描验证。
- 无 `SYS_ANDROID_LOG*`/trace 且仅有 `DUMPSYS_ACTIVITY` 的 ANR 事件仍会落随机兜底（本版
  未放宽为 activity-only CausedBy，保持保守防误并）；若采集端补齐现场或后续版本明确口径
  再评估。
