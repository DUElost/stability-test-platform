# 修复切流向导误删刚生成前端备份与回滚边界缺陷（#4598）

Status: implemented
Class: bug-fix

## Decision

针对独立审查单 `#4598` 证实的 P1 备份误删与 4 处 P2 边界缺陷，对 `tools/ops/wizard_control_plane_cutover.sh`、`.claude/skills/control-plane-deploy/SKILL.md` 与 `tests/test_ops_wizard_scripts.py` 做定点修复：

1. **修复 P1：绝不在验活前误删刚生成的前端回滚备份**：
   - 将旧 `dist-prod.bak-*` 裁剪从 `nginx reload` 之前移至 `nginx reload` 与 `_check_frontend_entry` **全部通过之后**；
   - 排序方式由易受旧包原始 `mtime` 影响的 `ls -dt` 改为按备份目录名时间戳倒序（`find ... -printf '%f\n' | grep -Fxv -- "$bak_name" | LC_ALL=C sort -r`），显式排除并强制保留本次刚生成的 `"$bak_name"`。
2. **修复 P2 回滚与卫生边界**：
   - Stage 1 校验目标 `target_real` 与 `current` 当前解析路径相同即拒绝同 rev 切流（`--dry-run` 与 `--yes` 均生效）；
   - 将后端回滚命令登记从 Stage 1 后移至 `mv -Tf current.tmp current` 实际成功之后，避免切换未发生时误输出后端重启回滚命令；`ln -sfn` / `mv -Tf` 失败时清理 `current.tmp`；
   - 前端目录移动统一使用 `mv -T` 防目录嵌套；`cp -a` / 备份 `mv` / 落位 `mv` 失败时自动清理 `frontend/dist-new-*` 残留目录；
   - 在 `.claude/skills/control-plane-deploy/SKILL.md` 阶段 B 补明：含脚本或 `tool_manifest.json` 变更与前端变更并存时，先不带 `--with-frontend` 完成后端切换与 scan/`--publish`，再切换前端。
3. **补强回归测试**：
   - 在 `tests/test_ops_wizard_scripts.py` 新增不倒拨旧备份时间的真实 `#4598` P1 复现用例（`dist-prod` `mtime` 早于两个历史备份，分别验证 `nginx reload` 失败与成功路径）、同 rev 拦截用例、`mv -Tf` 失败清理 `current.tmp` 且不打印后端回滚用例、以及前端失败不留 `dist-new-*` 断言。

## Alternatives

- **保留 `ls -dt` 仅对 `$dist_bak` 执行 `touch`**：否决——仍依赖文件 mtime，如果历史备份在排查中被触碰或时钟回拨仍会排位反转，且在 `nginx reload` 前删备份本身违反「验活后再清理」原则；改为验活后按名称时间戳排序并显式排除 `$bak_name` 彻底消除同类风险。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py tests/test_ops_wizard_scripts.py tests/test_deploy_skill_locked_venv_3569.py -q` → **23 passed**（含 `#4598` 真实 `mtime` P1 复现用例、`nginx reload` 失败与成功双场景、同 rev 拦截、`mv -Tf` 失败清理 `current.tmp` 且省略后端回滚、以及前端失败不留 `dist-new-*` 残留）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4918 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 下次生产维护窗口或隔离演练时，验证一次完整的「切换 → 双 rename 回滚」路径，通过后解除 `.claude/skills/control-plane-deploy/SKILL.md` §1.5 前端回滚命令的 `⚠️待校对` 标记。
