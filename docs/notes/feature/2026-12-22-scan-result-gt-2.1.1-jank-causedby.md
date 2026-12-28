# 登记 Scan-Result-GT 2.1.1：Jank/focus timeout CausedBy 增加 event_id/component/Task 根指纹

Status: implemented
Class: feature

## Decision

登记并发布外部工具包 `Scan-Result-GT@2.1.1`（append-only），对应 automation-toolkit 合入
PR #48（提交 `bd20961`）与版本提升 PR #49，tag `scan-result-gt/v2.1.1`（源码提交
`73ef0b1e96eb88c71c243222d016b84862e1c924`）。

工具对展锐 `Jank/focus timeout` 的 `CausedBy` 输出由单一 `focus timeout` 调整为可直接
比较的稳定复合指纹：

```text
focus timeout | id=<event_id> | component=<pkg/.Activity> | root=<Task根Activity>
```

- `id` 取自 `exp_main` / `unievent_info` 的 `event_id`（如 `102200004`）；
- `component` 取自 `appname` 归一化后的 `pkg/.Activity`；
- `root` 从事件包**已有** `DUMPSYS_ACTIVITY` 的 `Task ... Hist #0` 提取，仅用于区分
  `.SubSettings` 等通用承载 Activity 所在入口 Task；`root == component` 或无 dump 时省略；
- 不纳入 task id、pid、时间、窗口标题等易变字段；无身份时保留旧 `Jank | <component|package>` 回退。

登记产物：`/mnt/stp-aee/packages/Scan-Result-GT/2.1.1.tar.gz`
（`package_sha256` = `04138a73b479f49deb5534f2b67ca0007bdcfe73d69d773212f0f63358744ca7`，
`file_count=20`，`bytes=55028`），并在 `tool_manifest.json` 追记
`Scan-Result-GT@2.1.1`（`kind=tool`、`python=null`、`script=scan_result.py`、
`retired=false`）。

## Alternatives

- **在 Agent 侧新增实时采集（`dumpsys activity top` Active Fragment / vendor Intent extras）**：
  未纳入本次。当前修复只需从既有事件包日志提取可确认合并/区分的信息；实时页面级采集属于
  采集端后续事项，另立需求，不阻塞本版本。
- **只改代码不发布新包/不切配置**：否决。Agent 包解析以站点已发布 tar.gz 与
  `packages/manifest.json` 为准，必须发布登记并切换 `STP_*_UNISOC_SCAN_RESULT_PACKAGE_REF`
  才会生效。

## Verification

- automation-toolkit PR #48：`python -m pytest python-tools/stability_Scan-Result-GT/test/ -q`
  → `76 passed`；
- 真实 40 条 `Jank/focus timeout` 事件回放（`p532a_64only_userdebug ... MonkeyYloginfo`）：
  `dedup` 40 → 4 组（23 / 8 / 6 / 3）：
  - 23 条 `component=com.android.settings/.Settings$VpnSettingsActivity`
  - 8 条 `component=com.android.settings/.SubSettings | root=com.android.settings/.homepage.SettingsHomepageActivity`
  - 6 条 `component=com.android.settings/.SubSettings | root=com.android.settings/.Settings$NetworkProviderSettingsActivity`
  - 3 条 `component=com.android.settings/.Settings$DataUsageSummaryActivity`
- `package_tool_asset.py` 生成并发布站点包 `Scan-Result-GT/2.1.1.tar.gz`，sha256 与
  `tool_manifest.json` 登记一致；`release.json` 中 `git_dirty=false`、`git_commit` 与
  tag 对齐。
- 静态门禁：`tools/dev/check_tool_manifest.py --self-test`、
  `tools/dev/check_tool_manifest.py --base origin/main`、`tools/dev/check_script_packages.py`。

## Revisit

- 待新版本生效后复核控制面 UNISOC merge 与 Agent 扫描实际报表：`CausedBy` 应呈现上述复合
  指纹，旧 `focus timeout` 单值行不再生成；观察 40 条样本对应报表分组为 4 组。
- 现有旧事件包无 `DUMPSYS_ACTIVITY` 根信息时仍回退 `component` 级；若后续需要
  `SubSettings` 真实子页级区分，再在采集端补采 Intent extras / Active Fragment。
