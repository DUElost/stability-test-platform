# V2 USB-Net Go 防火墙原子替换、IPv6 隔离与跨端 RFC 1918 校验向量（#4624 U4）

Status: implemented
Class: bug-fix

关联：#4624（V2-PreCanary-Fix U4）、#4607 P1 #4、#4606-3。
边界：V1 `backend/agent/stp_agent_priv.py:1892-1965` 第三份校验拷贝按 Appetite 保留，留归 `#4606`；本变更仅覆盖 Go priv 入口与控制面委托契约。

## Decision

按 `#4624` v1.1 §3 U4 行与 §4.2 U4 验收项实施，先在 Linux/Go 与 Python 环境写失败单测坐实，再修复：

1. **Go `agent-go/internal/priv/usbnet_cmds.go`：`installUSBNetFirewall` 消除活链 `iptables -F` fail-open 窗口并补齐 IPv6 隔离**
   - 缺陷坐实：幂等重跑 `usbnet-ensure-bridge` 时，旧 `iptablesEnsureChain` 对已挂入 `INPUT`/`FORWARD` 的 `STP_USBNET_*` 活链先执行 `iptables -F`，尾部 `-j DROP` 消失并出现空窗；中途 `-A` 失败时更会留下无 `DROP` 的活链。
   - 修复：新增 `installUSBNetChainAtomic`，规则始终先写入未挂接的暂存链 `<chain>_STG`；全部规则建立后，先把父链跳转切到完整的暂存链（`-I parent 1 ... -j <staging>`），再删除旧活链跳转、`-F`/`-X` 旧链，最后 `iptables -E <staging> <live>` 原子改名（内核同步更新跳转引用），最后幂等确认父链跳转。暂存链被引用视为“上次中断的完整暂存链”（只在规则全量写完后才挂接跳转），下次运行继续完成交换；规则追加失败只清理未引用的暂存链，旧活链与跳转保持完整。
   - IPv6：`Runtime` 新增可注入 `IPv6SysctlBase`（默认 `DefaultIPv6SysctlBase=/proc/sys/net/ipv6/conf`）；`installUSBNetFirewall` 写入 `<base>/<bridge>/disable_ipv6=1`（`O_NOFOLLOW`、校验常规文件、失败以 `usbnetCmdError` 中止且不建任何防火墙链；仅当 base 目录缺失即内核无 IPv6 时跳过）。
   - teardown 与零残留检查同时覆盖 `*_STG` 链，并删除可能残留的指向暂存链的跳转。

2. **跨端 RFC 1918 / 子网不重叠 / 单播契约（`#4606-3`）**
   - `backend/agent/contracts/usb_net.py` 新增纯 stdlib 契约函数：
     - `validate_usbnet_subnet_cidr`：仅认 RFC 1918（`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`）、prefixlen `16..29`、主机位为 0，拒绝 `192.0.2.0/24`、`198.18.0.0/24`、`240.0.0.0/4`、`255.255.255.0/24` 广播段等保留/非 RFC 1918 网段；
     - `validate_usbnet_egress_subnets_disjoint`：拒绝跨出口（如 `direct` vs `vpn`）子网重叠；
     - `validate_usbnet_ipv4_unicast`：拒绝 unspecified/loopback/multicast/link-local 与 `240.0.0.0/4`（含广播 `255.255.255.255`）。
   - `agent-go/internal/priv/usbnet_conf_ledger.go` 以 `validateUSBNetSubnetCIDR` / `validateUSBNetSubnetsDisjoint` / `usbnetIsReservedIPv4` 实现同一语义；`ParseUSBNetConf` 在 profile 校验后执行跨出口不重叠校验。
   - `backend/services/host_capabilities.py` 仅在 L345-528 委托上述契约函数（`_validate_ipv4_unicast` 与 `_normalize_egress_profiles`），并保持 `422 INVALID_EGRESS_PROFILES` 错误码；契约 import 放在 L359 模块级（函数体之外），以满足 `tools/dev/check_inner_imports.py` 的“函数体内 import 只降不升”棘轮且不触碰 L345-528 以外的既有代码。
   - 新增共享向量 `backend/agent/contracts/usb_net_egress_vectors.json`；Python `tests/test_usbnet_egress_vectors_u4.py` 与 Go `agent-go/internal/priv/usbnet_u4_test.go`（通过仓库相对路径 `../../../backend/agent/contracts/usb_net_egress_vectors.json` 读取）双端断言 100% 一致。

## Alternatives

- **保留 `-F` 并在同链重放规则**：仍存在删除 `DROP` 到重建 `DROP` 之间的 fail-open 窗口，且中途 `-A` 失败时活链停在不完整状态；不采用。
- **用 `ip6tables` 对称专属链**：需要新增 `IP6TablesBin`/可执行信任/规则生命周期与 teardown 清理，且宿主机未必启用 ip6tables；按 `#4624` 允许的方案改用 `net.ipv6.conf.<bridge>.disable_ipv6=1`。
- **只补 `not is_reserved` / `is_global`**：Python `ipaddress.is_private` 与 `is_global` 对 `192.0.2.0/24`、`198.18.0.0/24` 等文档/基准段分类易漂移，且 Go `netip.Addr.IsPrivate()` 已只认 RFC 1918；改为显式 RFC 1918 白名单 + 跨出口不重叠，双端共享向量锁定。
- **Go 单测用跨模块 `//go:embed` 读取向量**：Go module 根在 `agent-go/`，跨模块 embed 不可用；按方案改为测试运行期读仓库相对路径。
- **把契约函数直接加入 `host_capabilities.py` 顶部 import**：会触碰 U4 并行 scope 之外的 `L1-344` 区域；改为在 L345-528 内模块级放置 import，避免与 `#4611` T1-5b 的 L1524-1918 并行冲突。

## Verification

- **先红（缺陷坐实）**：
  - `cd agent-go && go test -count=1 -run 'TestUSBNetFirewall|TestUSBNetConfRejects|TestUSBNetUnicast' ./internal/priv/`：6 个新测试失败，直接输出 `-F STP_USBNET_IN_DIRECT: fail-open window: filter/INPUT jumps to STP_USBNET_IN_DIRECT without terminal DROP (rules=[])`、`disable_ipv6` 仍为 `"0\n"`、`overlapping_direct_vpn` 被接受、`240.0.0.1`/`255.255.255.255` 被接受。
  - `./scripts/project_python.sh scripts/run_pytest.py tests/test_usbnet_egress_vectors_u4.py -q`：`7 failed, 1 passed`（保留段/重叠/广播单播均未拒绝）。
- **后绿**：
  - `cd agent-go && go vet ./... && go test -race -count=1 ./...`：全部 16 个包 `ok`（含 `internal/priv`）。
  - `./scripts/project_python.sh scripts/run_pytest.py tests/ -q`：`2808 passed, 20 skipped`（初跑 `2805 passed, 20 skipped` 的 3 项失败均已闭环：`test_inner_import_ratchet` 2 项因函数内 import 触发棘轮→改为模块级 import；`test_payload_root_clean_3112` 因新增文件未提交→提交后通过）。
  - `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/ -q`：`4038 passed, 2 skipped, 1 failed`；唯一失败 `test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails` 在 `main` 检出同提交复现同一失败（本机 `dialout` 组成员/udev 规则环境差异，与 U4 改动无关）。
  - 定向回归：`tests/test_usbnet_egress_vectors_u4.py` + `tests/test_agent_priv_usbnet.py` + `tests/test_agent_import_boundary.py` → `40 passed`；`backend/agent/tests/test_b13_u4_usb_net.py` + `test_b13_usbnet_runtime_closure.py` → `31 passed`；`backend/tests/services/test_b17_u2_host_capabilities.py` → `17 passed`；`tests/test_inner_import_ratchet.py` → 通过（`inner-imports` 实测 602 ≤ 基线 602）。
  - `./scripts/project_python.sh scripts/run_gates.py check:quick`：临时将 worktree `frontend/node_modules` 指向依赖完整的 sibling worktree（`knip 6.48.0` 且含 `openapi-typescript`；随即恢复原符号链接）后 **`[OK] check:quick (19 gates)`**；直接复用主检出旧 `node_modules` 时会在 `knip`（`openapi-typescript` unlisted）处失败，该现象在 `main` 检出复现，与本 PR 无关。
  - `-E` 语义实机验证（无 root 用户 netns）：`unshare -rn ... /usr/sbin/iptables -w -t filter -N OLD && ... -I INPUT 1 -i lo -j OLD && ... -E OLD NEW` 后 `-S INPUT` 输出 `-A INPUT -i lo -j NEW`（iptables-nft 1.8.11 与 `iptables-legacy` 同验）；另按完整暂存链交换序列（建 `STG` → 挂 `STG` 跳转 → 删旧跳转 → 清/删旧链 → `-E STG OLD` → `-C` 复核）在两种后端验证通过。

## Revisit

- 在真实宿主或 `15.201` 预演机复验 `usbnet-ensure-bridge` 幂等重跑、目标发行版 iptables 后端（nft/legacy）的 `-E` 行为与 `net.ipv6.conf.<bridge>.disable_ipv6` 路径存在性；若发现后端锁/版本限制，按 `#4624` §7 安全停止另行上报。
- 当前按方案仅对受控桥 `br-stpusb-*` 写 `disable_ipv6=1`，未对 slave 接口 `usbN` 逐口禁用 IPv6；如需端口级加固另立单。
- 单播校验仅拒绝 `240.0.0.0/4`（含 `255.255.255.255`）与既有 loopback/link-local/multicast/unspecified，保留 `198.51.100.0/24` 等文档段行为以兼容现有夹具；若后续要求全量拒绝非全局保留段另立单。
- V1 `backend/agent/stp_agent_priv.py` 第三份 `is_private` 校验拷贝仍存在，按 Appetite 不在本批修改，留归 `#4606` 在 V1→Go priv 切换窗口清零。
