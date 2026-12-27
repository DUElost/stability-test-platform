# control-plane-deploy 已知坑速查与专题参考（按需参考）

本文承接 [SKILL.md](SKILL.md) §6 的已知坑速查以及 §1 / §3 的专题参考细节。执行者在遇到特定故障（SP Flash Tool 缺库、CLI sweep、带外资源偏离）、或需要查阅历史迁移与 Phase 2b 灰度切换细节时读取本文。

## 已知坑速查（对应主 SOP §6）

| 坑 | 处置 |
|----|------|
| SP Flash Tool host 缺库 ✅2026-09-22 真机验证 | 五个包名与工具真实依赖**一致**（`ldd` 在控制面与真机各核一次：缺库主机上 `flash_tool` 有 11 个未解析依赖，正好含这五个；工具自带的 Qt4 在 `lib/` 里，不是系统前置）。**正经处置走平台 provisioning**：`POST /api/v1/hosts/{id}/flash-prereqs/ensure`（= `tools/ansible/playbooks/ensure_flash_prereqs.yml`，内含 `libglib2.0-0t64` 兜底 + dialout/udev 归位；ADR-0037 D5「provisioning 归位、运行期脚本不装包」）。逃生阀（平台不可用时）：`sudo -n apt-get install -y --no-install-recommends libice6 libsm6 libxrender1 libfontconfig1 libglib2.0-0`——Debian 13 上 `libglib2.0-0` 是过渡名，apt 装别名 rc=0，但**复查要用 `dpkg -s libglib2.0-0t64`**。实测 fleet 分布：48 台中 38 台齐、**10 台五库全缺（全在 `agent_legacy` 组）**，缺库主机上刷机前置检查会明确失败（不静默）；处置命令与探针见 `docs/notes/process/2026-09-22-sop-warn-items-verification.md` |
| MLD 拼写 | `getprop ro.product.model` 返回 `MLD-LX3`（连字符），`adb devices` 是下划线——以 getprop 为准 |
| 部署后代码 | 部署验证完成后按仓库流程走 PR 合入，不直推 main |
| 本地 ref 陈旧 | worktree 基于 origin/main 前必 fetch；构建前用 `merge-base --is-ancestor <PR mergeCommit> origin/main` 校验 |
| **CLI 跑 `run_sweep` 全量 = 被拒（fail-closed）**（✅2026-09-26 修复；原形态为静默打脏，#3315/#3333） | `run_sweep` 在**任何写动作之前**检查本进程 SocketIO server / Agent 命名空间（`agent_rpc_ready()`）：CLI/独立进程直接 `SweepNotReadyError`，**一行都不写**。原形态：verify RPC（`call_agent_rpc`）走 backend 进程内 socketio 长连接，CLI 里 48 台全 `AgentNotConnectedError`，但 CLI 返回形似成功（`hosts_verified=48/rows=2496`）——`host.script_packages_mode` 全被 None 打脏、账本按 `agent_offline`（state=unknown）落库并推进 `checked_at`，且 `stability_script_presence_sweep_timestamp` 是 `/metrics` 拉取期从库里 `min(checked_at)` 现算的 ⇒ 垃圾轮会把 `StabilityScriptPresenceSweepStale` 喂成新鲜（真 sweep 已死两天时 CLI 一跑即静音告警）。**立即全量重采**走 `POST /api/v1/script-presence/refresh-all`（admin + 60s 节流，backend 进程内跑）；**单机重核**仍走 `POST /refresh?host_id=`（实测 48 台 fail=0，列恢复 `{package:48}`；包模式 gauge 拉取期从列现算，刷完下一次抓取即可见）。全量 sweep 的常设触发点仍只有每日 cron（`script_presence_sweep_cron`，默认 09:30）。校准记录见 [calibration-log.md](calibration-log.md) |
| **热更新清带外资源**（2026-08-31 记录，**该形态已被修**） | 08-31 当时 `--delete` 会清掉 `resources/` 下非豁免目录（只有 `resources/mtbf/` 豁免）。**当前不再成立**：`stp_agent_priv.PROTECT_ONLY_PATHS = ["resources/***"]`（#1950/#2019，契约测试逐项锁定）把整棵 `resources/` 设为 protect-only——只防删除、不做 exclude，且必须写 `***`（尾斜杠只匹配目录节点本身）。`resources/` **之外**的带外文件仍会被 `--delete` 抹掉，故带外资源仍在最终热更新后放置 |
| **载荷根未跟踪文件**（#3112→bundle 形态） | checkout 时代由部署源守卫在部署时硬拦；Phase 1 后判据前移到**构建时**：bundle 复制工作树，未跟踪文件会随构建进发布根并改 desired digest——构建前照跑守卫（[SKILL.md](SKILL.md) §1 步 2），发布根内禁止手改（改动只发生在构建） |

## 专题参考 A：改 `host.id` 类迁移样例（对应主 SOP §1 步 5）

**本迁移样例**：`k8l9m0n1o2p3_align_host_id_with_ip_after_subnet_migration.py`
（把 20 台遗留旧网段 `host.id`（形如 `10-0-8-*`）对齐到新网段点转横杠规则
`10-0-15-{ip末段}`，等价变换验证过 6 FK 表 + 2 快照列，详见 Agent Note
`docs/notes/bug-fix/2026-08-28-align-host-id-with-ip.md`）。

## 专题参考 B：带外资源与 `resources_digest` 实测机理（对应主 SOP §3）

- **带外文件**：`resources/**` 是 protect-only（`stp_agent_priv.PROTECT_ONLY_PATHS = ["resources/***"]`，
  #1950/#2019，契约测试逐项锁定）——只防删除、不做 exclude，必须写 `***`（尾斜杠只匹配目录节点自身）；
  `resources/` **之外**的带外文件仍会被 `--delete` 抹掉，故带外资源仍在**最终**热更新之后放置。
  ✅2026-09-22 实测：连跑两轮 code 推送（48 台）后，主机 `resources/`（aimonkey 82M + flashtool 149M）
  仍在位且 mtime 未变 ⇒ 「code 推送不抹带外资源」成立。
- **「resources 已收敛」不能只看徽标**：主机上报的 `agent_resources_digest` 是部署流程**写进去的
  意图值**（`write-digest` 只校验 `sha256:<hex>` 格式、从不重算），不是主机实测——`plan_convergence`
  的 `resources_drift` 因此在比对「控制面写的值 vs 控制面期望」，主机真实内容不参与。
  ✅同日逐台复核（用**主机上同一份** `artifact_digest.py` 现算 48 台，先核对两侧模块 sha256 一致）：
  code 侧 48/48 与期望一致；resources 侧 **41/48 一致、7 台偏离**（差异只是 CRLF→LF，语义同一，
  但平台判其 converged 且永远不会收敛它）。要判 resources 真实到位，必须自算比对——
  探针与结论见 `docs/notes/process/2026-09-22-sop-warn-items-verification.md`，机制缺口是 issue #3128。

## 专题参考 C：ADR-0051 Phase 2a/2b 脚本包执行开关灰度（对应主 SOP §2 / §3）

- **ADR-0051 Phase 2a `package_sha256` 回填核验**（✅2026-09-23 实跑）：scan 响应包含 `package_backfilled` / `package_conflicts`，来源是仓根 `tool_manifest.json`。首次回填期望 `package_backfilled=210`、`package_conflicts=[]`；之后只读证明 `DATABASE_URL=… venv/bin/python -m backend.scripts.check_script_package_equivalence` 应 `EQUIVALENCE OK … backfilled=<行数>`。
- **ADR-0051 Phase 2b 脚本包执行开关灰度**（✅2026-09-23 灰度实跑）：在 `.env.backend` 加 `STP_AGENT_SCRIPT_PACKAGES=on|strict`，**重启后端**（API 路径的 env 来自后端进程环境）再 hot-update，响应 `env_keys_synced` 应含 `STP_SCRIPT_PACKAGES`。**digest 相等时 env-only 变更是 `nothing-to-converge`**（不下发），改开关值必须 `batch_hot_update --direct --force`。验证：`POST /script-presence/refresh?host_id=…`（走 verify_scripts 的整包核验并预热 `tools_cache`）后主机上 `find /opt/stability-test-agent/tools_cache -name .stp-verified | wc -l` = 全集版本数（实测 52），`journalctl -u stability-test-agent | grep -c script_packages_fallback_tree` = 0。全 fleet 无回退后再切 `strict`；**Phase 3 删目录前 fleet 必须全在 strict**（ADR-0051 v1.1）。
