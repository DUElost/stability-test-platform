# 控制面阶段 B 切流规范化向导与公共库（P1）

Status: implemented
Class: feature

## Decision

在 `tools/ops/` 新增一套轻量、双模式的运维向导公共库与首个生产切流规范化脚本，将 `.claude/skills/control-plane-deploy/SKILL.md` §0.5 阶段 B 反复手拼的切换、校验与回滚命令固化为可测试的代码资产：

1. **共享公共库 `tools/ops/wizard_lib.sh`**：
   - 提供 `wizard_banner`、`wizard_stage`、`wizard_confirm`、`wizard_run`、`wizard_expect`、`wizard_add_rollback` / `wizard_print_rollback`、`wizard_finish` 原语；
   - 支持三态模式：人工交互（默认，高危步 `y/N` 确认）、授权 Agent 非交互（`--yes`）、只读演练（`--dry-run`）；非 TTY 且未传 `--yes` 时 fail-closed 拒绝越过确认门禁。
2. **控制面阶段 B 切换脚本 `tools/ops/wizard_control_plane_cutover.sh`**：
   - 固化阶段 B 全部前置守卫与校准规则：校验 `--rev` 单层目录名、校验 `release-manifest.json` 存在、遇到 `DO-NOT-SWITCH.txt` 即拒、校验 `.env.backend` 未指回开发仓根（ADR-0051 D6）、原子切 `current` + 重启 + 30s `/health` 轮询；
   - 后端未达健康即硬停并打印精确回滚命令（带 `--has-migrations` 迁移回退告警），绝不继续换前端；
   - 可选 `--with-frontend` 按 §1.5 实跑口径执行同盘 `cp -a` + 双 rename 原子换包 + 仅保留最近 2 个 `dist-prod.bak-*` + `reload nginx` + 线上入口 `assets/index-*.js` 一致性核验，并输出双 rename 回滚命令（避免单 `mv` 套娃）。
3. **入口同步与隔离测试**：
   - 在 `.claude/skills/control-plane-deploy/SKILL.md` 阶段 B 顶部与 `docs/operations/README.md` §5 补充入口指针，保留原手工命令不删；
   - 新增 `tests/test_ops_wizard_scripts.py`（9 个用例覆盖 `bash -n`、路径穿越、`--dry-run`、`DO-NOT-SWITCH.txt`、D6 env 违规、非 TTY 无 `--yes`、`/health` 失败硬停、以及全隔离端到端 `--yes --with-frontend` 切换与备份清理）。

## Alternatives

- **只做纯交互式 TTY 向导（不允许 `--yes` 非交互调用）**：否决——生产切流在获得本次部署授权后亦常由 Agent 直接执行，纯交互式会导致 Agent 调用挂起或被迫退回手拼命令。
- **直接把脚本塞进 `control-plane-deploy/SKILL.md` 并删掉原手工命令**：否决——手工命令仍是排障、分步排查与单点回滚的透明参考，保留手工命令并以规范化脚本作推荐主入口更稳妥。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py tests/test_ops_wizard_scripts.py tests/test_deploy_skill_locked_venv_3569.py -q` → **16 passed**（含 `bash -n`、路径穿越、`--dry-run`、`DO-NOT-SWITCH.txt`、D6 env 违规、非 TTY 无 `--yes`、`/health` 失败硬停、前端入口不匹配失败与全隔离端到端 `--yes --with-frontend`；测试同步捕获并修复了 `wizard_lib.sh` 初版 `if "$@"` 后 `$?` 归零缺陷）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4895 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）与下次生产窗口真机演练校准

## Revisit

- 后续高频运维流程（如宿主机遗留 systemd unit 清理、新机接入前置核验）需要规范化时，复用 `tools/ops/wizard_lib.sh` 扩展新脚本即可；
- 首次在生产窗口实际跑通 `wizard_control_plane_cutover.sh --with-frontend` 后，按 SOP 约定在 `.claude/skills/control-plane-deploy/calibration-log.md` 追加一行实跑校准记录。
