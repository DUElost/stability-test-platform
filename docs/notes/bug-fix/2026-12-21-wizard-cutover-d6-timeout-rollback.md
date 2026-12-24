# 加固控制面切流向导：D6 单源软链校验、curl 超时封顶与失败回滚/半态自愈

Status: implemented
Class: bug-fix

## Decision

针对 PR #4585 合入后复核发现的 3 处非阻塞缺口（外加 `nginx reload` 失败分支）对 `tools/ops/wizard_control_plane_cutover.sh` 做最小定点加固，并补齐对应反例测试：

1. **严格校验 ADR-0051 D6 站点单源 env 链接**：
   - 先确认站点真身 `${RELEASES_ROOT}/env.backend` 存在；
   - 要求 `${target_dir}/.env.backend` 必须为符号链接（`-L`）且 `readlink -f` 严格等于 `${RELEASES_ROOT}/env.backend`，拦截普通副本、悬空链接、指向开发仓根或指向第三方路径的软链。
2. **`curl` 探针增加显式连接与总超时封顶**：
   - `_poll_health` 按剩余预算动态计算 `--connect-timeout`（≤2s）与 `--max-time`（≤3s 且不超过剩余时间），防止建连后挂起击穿 `HEALTH_TIMEOUT` 上限；
   - `_check_frontend_entry` 增加 `--connect-timeout 2 --max-time 5`。
3. **消除 `set -e` 下 bare `wizard_run` 吞掉回滚命令及前端半切换空窗**：
   - `ln -sfn` / `mv -Tf` / 前端 `mkdir` / `rm -rf` / `cp -a` / `mv` / `nginx reload` 全部改为显式失败处理并调用 `wizard_print_rollback` 后退出；
   - 若前端换包已把 `dist-prod` 移为 `dist-bak` 而第二步 `mv dist-new dist-prod` 失败，立即自动尝试将 `dist-bak` 移回 `dist-prod` 消除目录空窗；前端双 rename 回滚命令改为仅在 `dist-prod` 成功落位后登记。

## Alternatives

- **只靠 `trap ... ERR` 统一打印回滚命令而不做前端第二步 `mv` 自动复原**：否决——第二步 `mv` 失败时线上 `dist-prod` 已不存在，若只打印双 rename 回滚命令（先 `mv dist-prod ...`）会导致该回滚命令本身报错；原地尝试复原旧目录才能真正闭合半切换态。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py tests/test_ops_wizard_scripts.py tests/test_deploy_skill_locked_venv_3569.py -q` → **20 passed**（新增 4 组反例：普通副本/第三方软链 D6 拒切、挂起 `/health` 2s 超时封顶、`nginx reload` 失败输出完整回滚命令、前端第二步 `mv` 失败自动复原 `dist-prod`）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4901 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 首次生产窗口实跑本脚本时核验各阶段输出，若出现新的宿主机边界条件再按同模式补单测收口。
