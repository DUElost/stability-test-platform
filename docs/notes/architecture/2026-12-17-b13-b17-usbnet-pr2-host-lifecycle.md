# B13/B17 PR 2：主机待用设施与设备占用分离、非 `--force` `usbnet-teardown` 与禁用零残留闭环

Status: implemented
Class: architecture
Date: 2026-12-17
Requirement: `B13-B17-usbnet-pr2-host-lifecycle`
Related ADRs: [ADR-0071](../../adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md), [ADR-0066](../../adr/ADR-0066-unified-network-supply-and-usb-net.md), [ADR-0037](../../adr/ADR-0037-agent-host-privilege-boundary.md), [ADR-0059](../../adr/ADR-0059-contract-and-sop-writing-conventions.md)

## Decision

依据 Owner 在 `#4392`（`issuecomment-7730484069`）、`#4212`（`issuecomment-7730505045`）与 PR `#4499`（`issuecomment-7730515671`）发布的联合收敛主裁决，本 PR 在 PR 1（`#4501`，已合入 `acc17d23f`）的基础上，作为两枚串行 Draft PR 中的 **PR 2（主机重复开通、重收敛、禁用与回退）**，在不修改 `backend/agent/stp_agent_priv.py` 与 `agent-go/**` 的前提下，落地以下五项变更：

1. **统一受管状态探针（单一真相源 `backend/services/usbnet_host_probe.py`）**：
   - 将原分散在 `host_capabilities.py`、`host_maintenance.py` 与 `converge_host_capabilities.yml` 的三份远端残余核验脚本统一抽源至纯 stdlib 模块 `backend/services/usbnet_host_probe.py`（支持独立 `python3 -` / `python3 -c` 远端执行），由 `host_capabilities.py`（`--mode structured`）、`host_maintenance.py`（`--mode exit-code`）、`converge_host_capabilities.yml` 与 `update_agent.yml`（`--mode precheck` / `teardown-if-needed` / `verify-disabled`）共同消费，彻底消除三处脚本漂移；
   - 同步闭合 PR `#4499` 复核指出的 `host_maintenance.py` 对非零 `usbnet-status` 退出码 fail-open 的历史缺陷，并强化 Agent 台账 `usbnet-sessions.json` 与 `/etc/stp-usbnet.conf` 的 `O_NOFOLLOW` / `S_ISREG` 符号链接防护；
   - 严格区分**设备占用**（Agent 台账未完成义务 `RESERVED/PROVISIONING/ACTIVE/RELEASING/RELEASE_FAILED`、特权活跃绑定 `/run/stp-agent-priv/usbnet-bindings.json` + `usbnet-status.active_bindings`、内核真实网桥成员 `/sys/class/net/br-stpusb-*/brif` 与 `ip -o link show` `master` 关系）与**已授权待用设施**（已启用主机上零义务、零绑定且零网桥成员的授权 `br-stpusb-*` 空桥、`dnsmasq` 与 `STP_USBNET_*` 防火墙链）：
     - 已授权启用且无任何设备占用的待用空桥设施判为可收敛空闲（`status="idle"`、`facility_state="enabled_standby"`），解除历史空桥永久死锁重收敛 / 禁用 / 回退 / 孤儿窗口接管的问题；
     - 零网桥成员绝不覆盖活跃绑定、未完成义务、损坏或符号链接台账；未授权网桥、不可读 `brif`、未启用/已禁用主机上的任何受管网桥、`dnsmasq` 或 `STP_USBNET_*` 规则链，以及缺配置、旧 wrapper、非 root 无法读取 `/run/stp-agent-priv` 与无关 `ENOENT` 分支一律保持 fail-closed。
2. **控制面全源未释放会话门禁（`backend/services/host_upgrade_gate.py`）**：
   - 保留 `begin_host_upgrade` 在中止在跑 `JobInstance` 前先校验 `source in ("manual", "device")` 会话的既有顺序（ADR-0071 §4.3）；
   - 在活跃 `JobInstance` 归零或排空之后，新增 `active_unreleased_network_sessions_for_host` 复核全部来源（含终态 `JobInstance` 遗留尚未收口的 `source="job"` `RELEASING`/`RELEASE_FAILED`/`ACTIVE` 会话），任一未释放会话存在均返回 `HOST_HAS_ACTIVE_NETWORK_SESSIONS` 并释放维护窗口。
3. **维护窗口内非 `--force` `usbnet-teardown` 与禁用后零残留回读（`converge_host_capabilities.yml` + `update_agent.yml`）**：
   - 在写入 `/etc/stp-usbnet.conf` 前新增 `--mode teardown-if-needed` 步骤：先复用统一探针复核空闲，当目标为禁用/回退至禁用、移除已授权出口，或已启用出口的 `egress_profiles`（如上游 DNS 由 `114.114.114.114` 变更至 `223.6.6.6`）发生变化且存在对应受管设施时，调用现有**非 `--force`** 的 `/usr/local/sbin/stp-agent-priv usbnet-teardown --egress <egress>`（由特权 wrapper 在 `flock` 下二次校验零 `active_bindings`、推进 `min_allowed_iat_by_egress` 并完成 6 步零残留清理）；
   - 禁用或回退至禁用态改写 `/etc/stp-usbnet.conf` 与 `.env` 并按需重启 Agent 后，新增 `--mode verify-disabled` 回读核验：确认 `/etc/stp-usbnet.conf` 为 `usbnet_enabled=false` 且零 `br-stpusb-*` 网桥、零受管 `dnsmasq` 进程与 PID/租约文件、零 `STP_USBNET_*` `iptables` 规则链、零特权绑定与零 Agent 义务；任一残留即非零失败，阻止控制面误标 `disabled_by_policy`。
4. **回退快照与目标摘要修复（`backend/services/host_capabilities.py`）**：
   - 修复 `capture_rollback_snapshot` 在 `policy.egress_profiles is None` 时将 `_DEFAULT_DIRECT_EGRESS_PROFILE` 裸写（缺少外层 `"direct"` 键）的缺陷，并在 `prepare_capability_converge(action="rollback")` 对存量历史裸快照做兼容归一化；
   - `compute_capability_target_digest` 对 `usb_net` 启用态纳入生效的默认 `egress_profiles`，确保默认上游 DNS 更新后保存策略可正确驱动重收敛。
5. **ADR-0071 v1.1 同步与 PR `#4500` 并发影响核验**：
   - 同步更新 `docs/adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md`（v1.1 §3.6、§4.2）与 `docs/adr/README.md`，新增/修改的规则句按 ADR-0059 写作约定完成自查；
   - 已核对刚合入 `main` 的 PR `#4500`（`feat/v2-s2-u4b-go-agent-priv`，合入提交 `05cd4b48d` / `head=88da22ccd`，仅改 `agent-go/**` 与其 Note），并逐行核对 `agent-go/internal/priv/usbnet_cmds.go` 的 `cmdUSBNetStatus` / `cmdUSBNetTeardown` 与 Python `stp_agent_priv.py` 语义完全一致；本 PR 未改动 `stp_agent_priv.py` 或 `agent-go/**`，复用既有子命令契约，对 `#4500` 接口与夹具零影响。

## Alternatives

- **继续在 `host_capabilities.py`、`host_maintenance.py` 与两个 Ansible playbook 中各自维护内联探测脚本**：放弃。PR `#4499` 复核已暴露多副本漂移导致 `host_maintenance.py` 滞留 fail-open 缺口；统一抽源至纯 stdlib `usbnet_host_probe.py` 并在 Ansible 中经 `lookup('file', ...)` 消费，保证四条路径逐字节一致且可在隔离测试中直接以真实子进程验证。
- **在禁用或重收敛时使用 `stp-agent-priv usbnet-teardown --force`**：放弃。违背 Owner 主裁决与 ADR-0071「禁止在收敛/禁用阶段强拆活跃设备连接」硬约束；坚持调用非 `--force` `usbnet-teardown`，由控制面、探针与特权 wrapper 形成三层 fail-closed 护栏。
- **在 `usbnet_enabled=false` 后仍允许静默清理孤立空桥**：放弃。`stp-agent-priv usbnet-teardown` 在 `usbnet_enabled=false` 时按设计 fail-closed 拒绝服务，且已禁用主机上残留受管设施属于异常现场而非合法待用态；改为在改写禁用配置前先执行 `usbnet-teardown`，对已禁用主机上的孤立设施保持 fail-closed。

## Verification

- 隔离实子进程与仓级契约测试（cgroup 内存保护 runner，隔离 `sysfs`/`proc`/`iptables`/`ip` 沙盒，零宿主机文件系统依赖）：
  - `TESTING=1 JWT_SECRET_KEY=test-secret scripts/run_pytest.py -q backend/tests/services/test_b17_u2_host_capabilities.py tests/test_agent_priv_usbnet.py tests/test_flash_provisioning_prereqs_2133.py tests/test_agent_import_boundary.py tests/test_api_response_shape_contract.py` → **76 passed**（覆盖空白主机、旧 wrapper、缺配置、真实 `stp_agent_priv.py` 缺 `STP_AGENT_PRIV_CONF`、无关 ENOENT、非 root `/run/stp-agent-priv`、root 台账损坏/符号链接、已授权待用空桥可收敛、真实 `brif`/`master` 成员阻断、不可读 `brif` fail-closed、零成员不覆盖活跃绑定/Agent `RELEASING` 义务、未授权网桥阻断、已禁用主机孤立设施阻断、`teardown-if-needed` 禁用/DNS 变更/移除出口/纯端口变更 no-op/非 `--force` 断言/缺能力失败、`verify-disabled` 零残留通过与 6 项负向反例、真实 Ansible 2.19 渲染与 `/bin/sh -n` 校验、以及回退快照包装/历史归一化）。
- 隔离 testcontainers PostgreSQL 服务、API 与主机门禁套件（`TESTING=1`，未触碰生产库）：
  - `TESTING=1 JWT_SECRET_KEY=test-secret scripts/run_pytest.py -q backend/tests/services/test_b17_u1_host_gates.py backend/tests/api/test_b17_u2_host_capabilities_api.py backend/tests/services/test_host_maintenance.py backend/tests/services/test_host_upgrade_gate.py backend/tests/services/test_b13_b17_usbnet_runtime_closure.py backend/agent/tests/test_b13_usbnet_runtime_closure.py` → **101 passed**（含 `host_maintenance` 闭合非零 `usbnet-status` fail-open 与待用空桥孤儿接管实子进程回归、终态 `JobInstance` 遗留 `source="job"` `RELEASING`/`RELEASE_FAILED` 会话阻断升级门禁与禁用收敛 409 回归、以及待用空桥通过禁用收敛 API 回归）。
- 静态与治理门禁：
  - `ruff`、`compileall`、`env-inventory`（352 读取名一致）、`layering`（5 kept / 0 broken）、`orphan-models`、`gov-surface`（S1–S15、S5x 含 `docs/design/2026-semantic-ownership.md` S15③ 同步）、`ai-work`、`god-files`、`inner-imports`（602 ≤ 602）、`tool-contract-fixture`、`tool-manifest`（63 族 / 348 条目，56 族等价）、`transitions`（15 条 / 8 在途）、`proto-drift`、`sync-db-ratchet`（77/77）、`pollution`、`alembic-immutability`、`invariant-diff`、`ip-leak`、`export_openapi.py --check`（266 路径 / 524 Schemas 零漂移）→ **全部 PASS**；
  - `ansible-playbook --syntax-check playbooks/converge_host_capabilities.yml playbooks/update_agent.yml` → **PASS**；
  - 前端 `eslint`/`tsc`/`knip`/`openapi-typescript`（本 PR 未改动前端文件，隔离工作树无独立 `frontend/node_modules`，待远端 6 项 required CI 核验）。

## Revisit

- PR 2 独立复核并合入后，按 Owner 主裁决执行受控部署（严格遵守 PR 1 先热更新目标主机 Agent 代码、再发布激活 `setup_network@1.0.3` / `teardown_network@1.0.2` 的顺序），在不手工删改生产 `.84` 既有历史 `RELEASING` 行与空桥现场的前提下，执行联合真机验收清单 A1–A7 后再统一关闭 `#4212` 与 `#4392`；
- 后续在试点主机切换至已合入的 Go `stp-agent-priv`（PR `#4500`）二进制后，复用本 PR 的 `usbnet_host_probe.py` 实子进程矩阵验证 Python/Go 两种 wrapper 行为对称性。
