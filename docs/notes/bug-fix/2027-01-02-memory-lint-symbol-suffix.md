# `memory_lint.py` 剥离 `::symbol` 后缀避免断链误报（2027-01-02）

Status: proposed
Class: bug-fix

## Decision

在 `tools/dev/memory_lint.py` 的 `_strip_location_suffix()` 中追加 `_SYMBOL_SUFFIX_RE = re.compile(r"(?:::[A-Za-z_][A-Za-z0-9_.]*)+$")`，先剥离 `:行号` / `#L行号` 位置后缀，再剥离 Python / pytest 常见的 `::符号` 后缀（支持 `::func`、`::Class.method`、`::TestA::test_b` 及组合 `::func:370`）。

- 剥离后仍执行 `(repo_root / candidate).exists()` 检查，缺失文件继续报断链 ERROR；
- 仅匹配合法标识符段，尾部裸 `::` 不被静默吞掉。

## Alternatives

- **在记忆文件中一律去掉 `::symbol` 后缀**：弃。`path.py::symbol` 是高信噪比、抗行号漂移的引用形态，修改调用方习惯不如在工具侧做最小修复。
- **使用宽松的 `::.*$` 截断**：弃。会把非法片段或尾部裸 `::` 一并吞掉，削弱校验区分度。

## Verification

- `env -i PATH="$PATH" PYTHONPATH=. /home/debian13/stability-test-platform/.venv/bin/python scripts/run_pytest.py tests/test_memory_lint.py -q` → `51 passed in 0.11s`（含新增 3 个单测：合法符号后缀放行、缺失文件带符号仍报错、尾部裸 `::` 仍报错）；
- 以修复后的 `tools/dev/memory_lint.py --repo-root /home/debian13/stability-test-platform` 实测本机 Claude 记忆目录 → `结果：0 error / 83 warn`（退出码 `0`）；
- `ruff`、`compileall`、`env-inventory`、`check_governance_surface.py`（S1–S15、S5x）均通过；`check:quick` 因隔离新 worktree 未安装 `frontend/node_modules` 在 `eslint` 停止（本次未触碰前端文件，由 required CI 覆盖）。

## Revisit

- 若后续出现其他语言/格式的位置引用后缀（如 Go 方法接收器写法）引发真实误报，按同样「先证误报、只剥合法片段、保留存在性校验」原则增量补充，并同步 `tests/test_memory_lint.py`。
