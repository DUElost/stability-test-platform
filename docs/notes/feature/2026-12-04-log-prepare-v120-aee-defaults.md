# Agent Note: `log_prepare@1.2.0` 同步旧 `aee_prepare` 默认参数

Status: implemented
Class: feature

## Decision

新增脚本版本 `log_prepare@1.2.0`（在 `tool_manifest.json` 登记并通过 Alembic 种子迁移 `c20261204a1b2` 写入 `param_schema` 与 `default_params`），将旧 `aee_prepare@1.0.0` 的 MTK 默认配置完整同步至 `log_prepare`：

- `aee_mode = "3"`（确保 `persist.vendor.mtk.aee.mode` 为 `3`，启用 AEE EE 事件产出，避免出厂 `4` 导致无 `db.*` 报错日志）；
- `mtk_sublog_cmd = "set_sublog_4_5_0"`（开启 MTK 子日志）；
- 保留既有 `mobilelog_size_mb = 4096`、`mtk_auto_start = true` 与展锐 YLog 默认参数。

本 PR **不**追钉 `backend/schemas/pipeline_templates/*.json` 的 `script:log_prepare`（仍为 `1.1.0`）；在 `tests/test_pipeline_template_script_pins_2865.py` `EXCEPTIONS` 登记遮蔽窗口临时豁免，删除条件写明生产 `--publish` + `scan` 激活后再追平 `1.2.0` 并移除（同 ADR-0067 U2→U3 / `#2865` 先例）。

## Alternatives

1. **原地修改 `log_prepare@1.1.0` 的 `default_params`**：违反 `AGENTS.md` 硬不变量（已存在脚本版本的 `default_params` 不可原地修改）及 ADR-0051 / `#942` 种子迁移守卫，未采纳。
2. **仅在稳定性模板或各项目 `project_log_profile` 中逐个补填**：容易遗漏新建项目或手工创建的 Plan（如 `PlanRun #2026` 现场即因项目未配 `log_profile` 且 `1.1.0` 默认置空而漏采），因此作为脚本层第 2 层默认（`script_default`）下沉到 `log_prepare@1.2.0`，同时仍支持第 3 层 `project_preset` 与第 4 层 `step_override`（含显式 `null`）覆盖。

## Verification

- `check_script_packages.py`：56 个族树与 `tool_manifest.json` 最新登记等价，通过。
- `check_tool_manifest.py --base origin/main`：相对 `origin/main` append-only，通过。
- `ruff check` 与 `python -m compileall -q backend`：全部通过。
- `scripts/run_pytest.py backend/tests/services/test_log_prepare_v120_aee_defaults.py -v`：2 passed（覆盖种子幂等、`--publish` + `scan` 保留默认、`#942` 引用守卫、五层参数合并与 `null` 覆盖）。
- `scripts/run_pytest.py backend/tests/services/test_adr0067_u2_param_layering_4182.py -q`：15 passed。
- `tests/test_pipeline_template_script_pins_2865.py` 全 7 例：`EXCEPTIONS` 登记后 `#2865` pin 守卫通过。

## Revisit

- 本 PR 合入并完成生产 `--publish` 与 `POST /api/v1/scripts/scan` 激活 `log_prepare@1.2.0` 后：将 `backend/schemas/pipeline_templates/*.json` 的 `script:log_prepare` 从 `1.1.0` 切至 `1.2.0`，并从 `#2865` `EXCEPTIONS` 移除本条；再视需要切换存量 Plan（如 `Plan #303`），避免未发包先引用触发 precheck `script_verify_failed`。
