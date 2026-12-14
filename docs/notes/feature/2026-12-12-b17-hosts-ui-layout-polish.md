# B17 L2 前端布局与交互优化：`/hosts` 紧凑两行 Agent 列、快捷视角防折行与 `HostDetailDrawer` 能力前置上移

Status: implemented
Class: feature
Refs: #4392

## Decision

在批次 B17（`#4392`）真机 L2 金丝雀验收的真实浏览器目视巡检（`1440×900` 与 `1280×800`）中，发现 4 处影响主机页与能力配置体验的布局及状态问题：

1. **`/hosts` 表格 `Agent` 列过窄（`w-[114px]` / `w-[104px]`）导致单行 4 层堆叠**：版本号、对齐徽标、`供网:*`、`刷机:*` 竖向折成 4 行，单行高度膨胀至 ~88px（偏离虚拟列表 `estimateSize: 56`），1440×900 视口仅容纳 7 台主机。
2. **顶栏状态快捷视角栏孤项折行**：`FilterWorkbench` 顶行右侧同时塞入 `matchSummary`、`Agent 已对齐 X/Y · Z 台待热更新` 与 `+ 添加主机`，在 `1440×900` 下把末项「挂载异常」挤成孤零零的第二行。
3. **`HostDetailDrawer` 中「主机能力前置」被埋在底部**：位于长卡片「USB / Hub 与对账诊断」之下，运维打开抽屉后需向下滚动约 900px 才能配置/预检能力；卡片标题重复出现能力 ID（如 `usb_net USB 反向供网 (usb_net)`），32 位 `confirmed_instance_id` 完整平铺；且 `usb_net` 策略表单的「允许 USB 端口」纯手填缺乏本机在线端口辅助提示。
4. **策略保存与能力勾选项变更后残留旧 `dry_run` 预检横幅**：修改 `usb_net` 策略保存成功或切换选中能力芯片后，页面仍保留改动前的 `dry_run 预检结果`（例如旧的 `blocked [policy_missing]`），容易误导操作者。

本次做聚焦最小改动（零后端接口变更、零数据迁移）：
- **`frontend/src/components/network/ExpandableHostTable.tsx`**：
  - 将 `Agent` 列表头与单元格宽度调整为 `w-[172px] min-w-[164px]`，改为平衡两行布局（第 1 行：版本号 + 对齐徽标同行；第 2 行：`供网:*` + `刷机:*` 横向并排 `flex-nowrap`），恢复与主表其余列一致的 ~54–56px 紧凑行高；
  - 将 `host-agent-alignment-summary` 从 `FilterWorkbench` 顶行移至第二行主筛选条右侧（`lg:ml-auto`），释放顶行宽度消除快捷视角孤项折行。
- **`frontend/src/components/host/HostDetailDrawer.tsx`**：
  - 将「主机能力前置」区块上移至「Agent 版本」正下方（「USB / Hub 与对账诊断」之前），并同步更新 `uhubctl_status === 'unavailable'` 提示文案中的方位词（`下方` → `上方`）；
  - 在 `handleSavePolicy` 成功分支与能力芯片 `host-cap-select-*` 点击时递增 `dryRunSeqRef` 并立即清空 `dryRunResult`；
  - 去除卡片标题中与 `capability_id` 重复的尾部 `(usb_net)` / `(flash)`，将 `confirmed_instance_id` 缩写为前 8 位并在 `title` 保留完整 ID；
  - 在打开 `usb_net` 策略编辑器时按需懒加载本机在线设备 `usb_devpath`（`api.devices.listPage({ host_id, status: 'ONLINE', limit: 50, projection: 'full' })`，带主机切换会话隔离与静默降级），在「允许 USB 端口」输入框下方展示可一键点击增删的端口芯片及设备串号 tooltip。

## Alternatives

- **折叠健康态的「USB / Hub 与对账诊断」而保留区块原序**：仍需用户理解并展开，且会影响部分直接巡检 USB 诊断的习惯与单测直显假设；直接将「主机能力前置」提至「Agent 版本」下方既保持所有诊断默认展开可见，又让高频能力配置与热更新相邻。
- **隐藏「挂载异常」或折叠快捷视角进下拉菜单**：会削弱运维首屏异常态势感知；将本应属于统计摘要的 `Agent 已对齐` 挪到空旷的主筛选行右侧，零信息损失且 `1440×900` / `1280×800` 均自然单行。

## Verification

- `npm --prefix frontend run type-check`（`tsc --noEmit && tsc --noEmit -p tsconfig.node.json`）：PASS。
- `npx --prefix frontend eslint src/components/network/ExpandableHostTable.tsx src/components/network/ExpandableHostTable.test.tsx src/components/host/HostDetailDrawer.tsx src/components/host/HostDetailDrawer.test.tsx --max-warnings 0`：PASS（0 warnings）。
- `npx --prefix frontend vitest run src/components/host/HostDetailDrawer.test.tsx src/components/network/ExpandableHostTable.test.tsx src/pages/hosts/`：**4 files / 87 passed**（含新增抽屉区块顺序、去重标题、实例 ID 缩写、保存策略与芯片切换清空旧 `dry_run`、在线端口快选与紧凑 Agent 列单测）。
- `scripts/run_pytest.py tests/test_frontend_filter_workbench_guard.py`：**8 passed**。
- `scripts/run_gates.py check:quick`：**17/17 gates PASS**；`tools/dev/check-internal-ip-leak.py`：PASS。
- `stp-ui-review`（`4995dfedc`）真实 Chromium 双视口（`1440×900`、`1280×800`）与浅/暗双主题目视核验：空闲态、筛选态（含 `重置筛选`）、抽屉展开态与 `usb_net` 策略编辑态均满足 `docOverflow === 0`、主行高收敛至 `54px`、顶栏 8 项快捷视角全程单行不折行、「主机能力前置」首屏直显免滚动；验证完毕后已执行 `ui_review_env.py down` 销毁预览容器。
- 远端 6 项 required CI：待 PR 推送后观察。

## Revisit

- 注意开放中的 Draft PR `#4466`（`feat/ui-phase2a-workbenches-and-drawers`）同样改动 `ExpandableHostTable.tsx` 与 `HostDetailDrawer.tsx`，任一单先合入后另一单按常规 rebase 解决上下文冲突即可。
