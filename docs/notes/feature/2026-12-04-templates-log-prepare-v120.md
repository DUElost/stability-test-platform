# Agent Note：11 套稳定性模板 `log_prepare` 升级至 `1.2.0`

Status: implemented
Class: feature

## Decision

在 `log_prepare@1.2.0`（PR #4363）完成控制面部署、`--publish` 发包及 `POST /api/v1/scripts/scan` 激活后，将 `backend/schemas/pipeline_templates/*.json` 中全部 11 套稳定性模板（`aging_ddr`、`ddr`、`gpu`、`monkey`、`monkey_watcher_patrol`、`mtbf`、`powercycle`、`powercycle_adb`、`sleep`、`sleep_adb`、`standby`）的 `script:log_prepare` 版本由 `1.1.0` 升级至 `1.2.0`，使新派发的稳定性专项默认携带 `aee_mode="3"` 与 `mtk_sublog_cmd="set_sublog_4_5_0"`。

## Alternatives

- 不升级模板、仅靠项目 `project_log_profile` 逐一配置：新建项目或未配置 `log_profile` 的项目仍会回退设备出厂 `aee.mode=4` 导致无 AEE 报错日志，因此模板侧需同步切换至 `1.2.0`。

## Verification

- 生产激活前检：`check_script_packages.py --publish --packages-root /mnt/stp-aee/packages` 新落位 `log_prepare@1.2.0`，`POST /api/v1/scripts/scan` 回填 `package_sha256`（`package_backfilled=1`，`conflicts=[]`，`package_conflicts=[]`）。
- `scripts/run_pytest.py backend/tests/api/test_pipeline_templates_stages.py -v`
- `check_governance_surface.py --check --base origin/main`、`check_script_packages.py`、`check-internal-ip-leak.py --check`

## Revisit

- 既有已保存的存量 Plan（如 `Plan #303`）仍保留其已落库的 `log_prepare@1.1.0`，如需让存量 Plan 生效，需在业务窗口按需更新对应 Plan 步骤版本至 `1.2.0`。
