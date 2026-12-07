# 修复 main CI：#3289 seed 面棘轮登记 `log_prepare@1.2.0`

Status: implemented
Class: bug-fix

载体 issue：[#3289](https://github.com/DUElost/stability-test-platform/issues/3289)
触发：main tip `0b036a5c` 上 CI #6343 / #6347 / Main CI backstop #148
`backend-test` → `tests/test_seed_default_params_face_3289.py::test_seed_face_matches_registered_baseline`

## Decision

`#4363` 经 Alembic 迁移 `c20261204a1b2` **有意**种子 `log_prepare@1.2.0` 非空
`default_params`（相对 `1.1.0` 新增 `aee_mode`、`mtk_sublog_cmd`，并保留
`mobilelog_size_mb` / `mtk_auto_start` / `ylog_*`），但未同步
`tests/fixtures/seed_default_params_face_3289.json`。按 `#3289` 棘轮要求，把
`log_prepare@1.2.0` 七键显式登记进 `seed_face`，并在 `_meta.note_20261206` 留痕。

本单**不**改模板 pin / Plan 追钉（那是 `#4369` 的范围）；也不回退 `#4363` 的
seed——漂移与登记面不一致，不是 seed 本身错误。

## Alternatives

- **回退 / 清空 `log_prepare@1.2.0` seed**：否决——违反 `#4363` / ADR-0067 把
  AEE 默认下沉到脚本层第 2 层的决策，且已存在版本的 `default_params` 不可原地
  清空。
- **把模板升级并进本 PR**：否决——与棘轮失败无因果关系；模板工作保持在 `#4369`。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py tests/test_seed_default_params_face_3289.py -v`
- （可选）同文件两条：`test_seed_face_matches_registered_baseline` +
  `test_registered_exceptions_are_absent_from_seed_face`

## Revisit

- 后续若再种子新的非空 `default_params` 键集，必须同 PR 更新本 fixture，并在
  `#3289` 注明——这会改变多站点新站的执行语义。
- `install_apk@1.0.1` / `apk_path` 登记例外仍待 owner 裁 a/b，与本棘轮无关。
