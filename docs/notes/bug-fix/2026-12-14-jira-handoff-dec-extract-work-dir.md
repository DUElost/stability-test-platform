# Jira Handoff 过渡期 `.DEC` 补解独立工作目录、剩余空间前检与 CPU `nice` 隔离

Status: implemented
Class: bug-fix

## Decision

2026-12-14 生产主机发生一次根盘 NVMe（`/` 与 PostgreSQL 共享块设备）被批量 `.dbg` 解包写满引发 PG 崩溃恢复与写延迟飙升的事故。排查同时确认：本机 NVMe 块设备内核 I/O 调度器为 `[none]`，仅靠 `ionice -c 3` 对 NVMe 队列不产生限流效果；而控制面 B11-U3 过渡期代表 `.DEC` 补解（`backend/services/jira_handoff_export.py`）此前仍直接落系统 `/tmp`（即根盘 `/`），且无剩余空间前检与 CPU `nice` 降权。

本次在控制面 B11-U3 过渡期补解路径补齐三道资源隔离防线（全部向后兼容、有安全默认值）：

1. **独立工作目录旋钮（`STP_JIRA_HANDOFF_DEC_EXTRACT_WORK_DIR`）**：新增可选配置项，支持将 `ensure_dec_for_entry()` 的临时解包目录指向与根盘 / PostgreSQL 物理隔离的数据盘（如 `/mnt/stp-aee/tmp-handoff-dec`）；未配置时回落系统临时目录。配置路径在 `mkdir` 前后均经 `_assert_no_symlink_in_ancestors()` 校验，拒绝自身及祖先目录的符号链接。
2. **补解前可用空间硬门槛（`STP_JIRA_HANDOFF_DEC_EXTRACT_MIN_FREE_MB`，默认 `512` MiB，`0` 关闭）**：调用 `shutil.disk_usage()` 前检工作目录所在文件系统剩余空间；不足时在进入并发计数与子进程前 fail-closed 返回 `507`（`handoff_dec_extract_disk_low`），避免将根盘或工作盘写满。
3. **CPU `nice` 降权（`STP_JIRA_HANDOFF_DEC_EXTRACT_NICE`，默认 `15`，范围 `0–19`，`0` 关闭）**：在 `_run_aee_extract_isolated()` 中与既有 `ionice -c 3` 联用（`ionice -c 3 nice -n <level> <tool> <work_dbg>`），在 NVMe `[none]` 调度器下仍能有效让渡 CPU 给控制面 uvicorn 与数据库进程。
4. **环境配置与文档同步（ADR-0042）**：同步更新 `backend/.env.example` 与 `docs/development/environment-variables.md`（正文表 + `tools/dev/env_inventory.py --write` 生成附录）。

## Alternatives

- **硬编码 `/mnt/stp-aee` 作为补解工作目录**：否决。开发机、CI Runner 与不同部署站点未必存在 `/mnt/stp-aee` 挂载点；保持默认回落 `tempfile.gettempdir()` 并通过 `STP_JIRA_HANDOFF_DEC_EXTRACT_WORK_DIR` 在生产环境显式指向独立数据盘，同时在默认路径上也享有 `512 MiB` 空间前检与 `nice -n 15` 保护。
- **仅靠 `ionice -c 3` 隔离**：否决。Linux NVMe（blk-mq `[none]` 调度器）默认忽略 CFQ/BFQ I/O 优先级类别，必须把临时解包物理迁出系统/数据库盘并叠加 `nice` 与空间门禁。

## Verification

- 定向单测：`unset TEST_DATABASE_URL && JWT_SECRET_KEY=test-secret .venv/bin/python scripts/run_pytest.py backend/tests/services/test_jira_handoff_b11_u3.py -q`
- 环境变量清单与门禁：`.venv/bin/python tools/dev/env_inventory.py --write` 后执行 `.venv/bin/python scripts/run_gates.py check:quick`（含 `env-inventory`、`env-key-drift`、`ruff`、`layering`、`gov-surface` 等全项）与 `tools/dev/check-internal-ip-leak.py --check -q`

## Revisit

- 生产控制面合入并部署本 PR 后，建议在 `stp-releases/env.backend` 配置 `STP_JIRA_HANDOFF_DEC_EXTRACT_WORK_DIR=/mnt/stp-aee/tmp-handoff-dec`（与根盘 NVMe 物理隔离）。
- 当全量 Agent 已在代表证据上送前产出完整 `*.DEC/__exp_main.txt`、过渡期补解下线时，连同 B11-U3 过渡补解代码一起回收这组环境变量。
