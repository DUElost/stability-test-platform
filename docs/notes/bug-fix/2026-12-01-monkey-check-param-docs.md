# 修复 monkey_check 参数文档读取识别与 2.0.5 新增键登记

Status: implemented
Class: bug-fix

日期：2026-12-01　基线：`origin/main@164c9d91e`

## Decision

- `monkey_check@2.0.5` 将 `max_offline_seconds` 与新增键 `max_monkey_dead_seconds` 收敛为共用助手 `_resolve_max_seconds(args, param_key, env_key, default)` 读取，导致 `backend/tests/services/test_param_docs_content.py` 中的 `_read_paths()` AST 扫描器漏识两键并触发 `test_head_version_has_no_invented_entries[monkey_check]` 失败。
- 在 `backend/tests/services/test_param_docs_content.py::_read_paths` 中将 `_resolve_max_seconds` 与 `_param_or_env` 同等识别（读取第 2 参数字符串常量作为参数键）。
- 在 `backend/schemas/param_docs/monkey_check.json` 中为 `2.0.5` 起新增的 `max_monkey_dead_seconds` 补全参数说明（`version_range.min_inclusive = "2.0.5"`）。

## Alternatives

- 曾考虑在 `monkey_check.py` 中还原成两处直接 `args.get(...)`，但会破坏已合入发布的 `monkey_check@2.0.5` 代码并要求再次发版；扩展 `_read_paths()` 兼容 `_resolve_max_seconds` 更为简洁且不改脚本发布包。

## Verification

- `scripts/run_pytest.py backend/tests/services/test_param_docs_content.py backend/tests/services/test_param_docs_registry.py -q`：`132 passed, 1 skipped`（`monkey_check` 全部通过）。
- `ruff check backend/tests/services/test_param_docs_content.py`、`check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py --check`：通过。

## Revisit

- 后续若其他首批 10 族脚本引入新的共用参数读取封装函数，应同步更新 `test_param_docs_content.py::_read_paths`。
