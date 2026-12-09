# B13 S3: PlanExecute / NetworkSupply UI 清理与 ADR-0066 v2.1 收口

Status: implemented
Class: feature

- **关联单**：Refs #4212（`issuecomment-7338548399`；前置：`#4328` `B13-S1`、`#4332` `B13-S2`）
- Branch: `feat/b13-s3-cleanup-adr`

## Decision

1. **Plan 发起页无池 `usb_net` 放行**：
   - `frontend/src/components/execution/plan-execute/networkPoolRequirements.ts` 新增 `allowsPoollessUsbnet` 与 `autoPoollessUsbnet`，与后端 S1 `PlanNetworkRequirements.allows_poolless_usbnet` 口径一致；
   - `frontend/src/pages/execution/PlanExecutePage.tsx` 与 `frontend/src/components/execution/plan-execute/DispatchCockpit.tsx` 仅在 `autoPoollessUsbnet` 为真时展示「自动开启 USB 直连供网」并省略资源池请求；在 `allowsPoollessUsbnet && !autoPoollessUsbnet`（即 `setup_network(required_type="", required=false)` 默认可选配置）时明确提示选择「不连接（默认）」会跳过新建连接（已手动开网设备复用并保留），避免文案自相矛盾；仅纯 `wifi` 必选 Plan 要求选池。
2. **`/network-supply` 管理面收敛**：
   - `frontend/src/pages/network-supply/NetworkSupplyPage.tsx` 移除「手动开启调试供网」独立选机弹窗与新建 `usb_net` 池表单项，将手工批量开关引导至 `/devices`，保留 WiFi 资源池管理、全网受管会话查看、强释与专用审计放行兜底，并将历史 `usb_net` 池卡片标为「历史只读」。后端 `POST/PUT /api/v1/resource-pools` 暂保留对 `usb_net` 兼容输入与既有 `test_b13_u1_network_supply.py` 用例，已在 `ADR-0066` v2.1 中注明「后端建池收口后置」。
3. **ADR-0066 v2.1 收窄裁定同步**：
   - 在 `docs/adr/ADR-0066-unified-network-supply-and-usb-net.md` 记录 v2.1 首期收窄裁定与 `B13-S1` / `B13-S2` / `B13-S3` 切片边界及后置项（跨池恢复、`device_desired_network` 长期策略、重启无限自动重建、VPN 出口）。

## Alternatives

- 在 `DispatchCockpit` 保留虚拟/预置 `usb_net` 池并在表单隐藏：增加多余抽象层，且与「USB 脱离建池」裁定相悖，故直接不建不选池。
- 彻底删除 `/network-supply` 会话列表页：会话监控与 `RELEASE_FAILED` 审计放行（`usbnet-revoke` + 欠账放行）仍属必备安全/归还兜底，故保留观测与放行能力、仅移除手动开启弹窗与新建 `usb_net` 池入口。

## Verification

- 目标 Vitest 套件（`networkPoolRequirements.test.ts`、`NetworkSupplyPage.test.tsx`、`PlanExecutePage.test.tsx`、`DevicesPage.test.tsx`）与 `npm run type-check`、`npm run lint -- --max-warnings 0`。
- `scripts/run_gates.py check:quick`（覆盖 `gov-surface`、`contract-sop` 相关规则检查、`eslint`/`tsc`/`knip`/`ip-leak`/`pollution`）。

## Revisit

- 待 `B13-S1` (`#4328`) → `B13-S2` (`#4332`) → `B13-S3` 顺序复核合入并在 Debian 13 试点机完成三条真机路径验收后，再单独评估 Phase 2 `usb_net + vpn` 与跨池策略恢复需求。
