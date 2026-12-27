# Agent Note: `oobe_skip@1.1.5` P532 Tinno SetupWizard 先禁入口再停进程并等待桌面

Status: implemented
Class: bug-fix

## Decision

针对 P532 项目 `com.tinno.setupwizard` 在测试准备阶段发生 JE 的疑似竞态，登记
`oobe_skip@1.1.5`（`flash_unisoc.json` / `flash_unisoc_bsl.json` /
`flash_unisoc_bsl_vbus.json` 模板 pin 同步升至 `1.1.5`）：

1. **仅作用于 `com.tinno.setupwizard`（P532 项目实测独占命中，不影响其他项目）**：
   - 清场顺序改为先按 user 0 逐个禁用入口组件
     `.ui.WelcomeActivity`、`.receiver.BootReceiver`、`.receiver.UserUnlockReceiver`
     （`pm disable --user 0 <pkg>/<component>`），
     再执行 `am force-stop --user 0 <pkg>`，最后保留整包禁用
     `pm disable --user 0 <pkg>`（失败回退 `pm disable-user --user 0 <pkg>`）
     以维持跨重启持久禁用与既有 `verify_wizard_cleared` 硬校验；整包禁用发生在
     进程停止且入口已禁之后，不再存在「停止后又被拉起」的窗口。
   - 其他向导包（Google SUW / Tinno FactoryOOBE 等）保持 `1.1.4` 的
     `am force-stop <pkg>` → `pm disable <pkg>` 原行为与原参数，不做任何改动。
2. **正常桌面等待**：Tinno 路径清场后新增 `wait_for_desktop_seconds`
   （默认 30s，0 表示只观测一次）轮询 `mCurrentFocus`，要求焦点落到 HOME 解析包或
   已知 launcher 且不在向导上；超时则 `desktop.ok=false` 并判本步失败，避免设备
   仍在 SetupWizard 时即返回成功、后续 Monkey 过早启动。
3. **可观测性**：新增 `disable-entry:<component>` 命令记录、`desktop-ready` /
   `desktop-timeout` 进度戳与 `metrics.desktop` 字段。

## Alternatives

- **全局调整所有向导包的先后顺序**：否决；用户确认只有 P532 命中
  `com.tinno.setupwizard`，其他项目无需承担行为变更风险。
- **Tinno 路径只禁三个入口组件、不再整包禁用**：否决（不采纳为最小实现）；
  入口组件禁用已能阻止拉起，但保留 force-stop 之后的整包禁用可维持跨重启的
  完整禁用与既有 `verify_wizard_cleared` 判据，且此时已无存活进程可被竞态命中。
- **维持 `ui_focus` 仅诊断、不做桌面硬门**：否决；研发要求所有清场命令完成后
  设备进入正常桌面再启动 Monkey，焦点仍在向导/未到桌面时应明确失败。

## Verification

- `env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/agent/tests/test_oobe_skip_v110.py -q` → **15 passed**（含 Tinno 三入口先于 force-stop、桌面等待轮询成功/超时失败、非 Tinno 顺序不变）。
- `env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/agent/tests/test_oobe_skip_v110.py backend/agent/tests/test_device_flash_scripts.py backend/agent/tests/test_device_script_misc_fixes.py tests/test_pipeline_template_script_pins_2865.py -q` → **42 passed**。
- `env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py tests/test_adr0033_d0_d2_gates.py tests/test_adr0051_phase2a.py tests/test_param_docs_content.py -q` → **149 passed, 1 skipped**。
- `tools/dev/check_script_packages.py --register oobe_skip 1.1.5` → **OK**（sha `71a93092c179`，2 文件）；`check_script_packages` / `check_tool_manifest --base origin/main` → **OK**。
- `scripts/run_gates.py check:quick`：schema-at-head、env-inventory、ruff、eslint、tsc 通过，**在 knip 失败**（frontend `openapi-typescript` unused devDependency / unlisted binary，非本单改动，待处理）。

## Revisit

- 合入后按 `script-versioning.md` 完成 `--publish --packages-root /mnt/stp-aee/packages`
  → `POST /api/v1/scripts/scan` → 既有展锐刷机 Plan 的 `oobe_skip` 步骤重指 `1.1.5`。
- 真机 P532 验证 JE 是否消失、是否稳定落到 `com.android.launcher3`；若
  `dumpsys window` 在个别固件返回空焦点导致桌面门超时，再评估放宽或增加诊断。
- `flash_firmware` 锁内 `_vbus_skip_oobe`（MTK `adb_reboot` / `vbus_cycle`）不在
  P532 展锐路径，本单不改；若 MTK 出现同形态问题再单独评估同步。
