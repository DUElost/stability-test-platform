# aimonkey 统一变体包（20261230）与按设备 Android SDK 选择 APK

Status: implemented
Class: feature

## Decision

2026-12-30 生产实证：`aimonkey@20261225`（2026-12-25 为 V553AA / Android 17 / SDK 37 新增）在 P532AA（Android 16 / SDK 36）上导致 Monkey 触摸注入全部被 `InputDispatcher` 拒绝（`Inconsistent event: Invalid DOWN event - pointers already down` / `ACTION_MOVE touching pointers don't match`），进程存活、AiMonkey2 持续选动作但界面不切换；单机对照（`3471` / `JS9608965`，SDK 36，重启后）确认旧 `aimonkey@20260317` APK 正常（40s 内 1154 条动作、0 条真实 Inconsistent event、焦点切到 `CloudOsWhatsAppActivity`）、新 APK 失败。已正常 abort 当时 90 台无效 Monkey 专项（无欠账）。

方向裁决：**不再用「多工具版本并存 + 按项目/Android 版本手工 pin 脚本版本」**，改为单一统一工具 bundle 版本 + 数据驱动选变体：

1. 新增工具版本 `aimonkey@20261230`：公共文件沿用 20260317 的 31 个成员（与 20261225 除 APK 外逐字节一致）；新增
   - `variants/android-16/aimonkey.apk`（20260317 APK，sha `924aa877…`）
   - `variants/android-17/aimonkey.apk`（20261225 APK，sha `b1bfae64…`）
   - `variants.json`：`android_sdk <= 36 → android-16`，`android_sdk == 37 → android-17`；未知 SDK fail-closed。
   `20260317`、`20261225` 保持不可变（仅供在途 Run 与历史复现），不回写。
2. 消费族新版本 `monkey_resource_push@1.1.4`、`monkey_test@1.2.6`：
   - `requires_tools.aimonkey.version = 20261230`；
   - 推送前读取设备 `ro.build.version.sdk`，由脚本包内 `_aimonkey_variant.py` 按 `variants.json` exact-match 选择 APK，推送为 `/data/local/tmp/monkey.apk`；无 SDK / 无匹配 / 多匹配 / 坏清单 / 越界路径 fail-closed；无 `variants.json` 的旧布局兼容根 `aimonkey.apk`（显式 `aimonkey_dir` override/旧夹具）；
   - metrics 记录 `aimonkey_variant`、`device_android_sdk`、`aimonkey_apk_sha256`。
   - 选择逻辑内置于脚本包（两族同一份 `_aimonkey_variant.py`，测试钉逐字节一致），不新增 Agent 共享模块依赖——新脚本包发布/scan 后即可生效，无需等主机 Agent 热更新。
3. 模板 `monkey.json` / `monkey_watcher_patrol.json` 将 `monkey_resource_push` pin 追平 `1.1.4`；`monkey_test` 无模板引用，版本照常登记。

## Alternatives

- **多工具版本并存 + 按项目/Android 版本 pin 不同 monkey 脚本版本**：每出现一个 Android 版本/项目分叉就发一套脚本版本并手工重指，且要求规划者知道设备 SDK；弃。
- **在脚本里写 `if product == "V553AA"` / 机型硬编码**：项目特例进入代码，未来新 Android 版本继续裂变；弃。
- **新增通用「工具版本兼容解析器」**：能按设备事实在多个工具版本间选，但需扩展 `requires_tools` 契约并改 Agent 运行时/控制面预检，实施与发布面大于当前需求；本方案先把矩阵声明与选择器收敛在一个 bundle 内，保留未来演进空间；弃（暂缓）。
- **原地改 `aimonkey@20261225` / 只替换主机缓存**：违反 ADR-0051 已发布单元不可变且打断在途 Run；弃。
- **把选择器放 `backend/agent/aimonkey_paths.py` 共享模块**：需要全 fleet Agent 热更新才能让新脚本运行（P532AA 主机正跑长稳被跳过）；弃，改由脚本包自带并加一致性测试，避免两族漂移。

## Verification

- `package_tool_asset.py --src /tmp/aimonkey-20261230-src --name aimonkey --version 20261230 --kind tool --script-relative MonkeyTest.py --python-absent` → 34 files / 55,206,440 bytes，sha `bba9fdd34a7006be146b50c2a808dd04be82760776eb5bd9182d3df5cd559b35`；`--write-manifest` 登记。
- `check_script_packages.py --register monkey_resource_push 1.1.4` / `--register monkey_test 1.2.6` 登记并 `check_script_packages` 57 族树等价通过。
- 单测：`backend/agent/tests/test_aimonkey_variant_bundle.py`（SDK36/37 选择、未知/缺失 SDK fail-closed、多匹配/坏清单/越界/缺文件拒绝、旧布局兼容、两族 helper 一致、两脚本推送路径与 metrics）；既有 monkey 黑名单/看门狗/进度打戳/模板 pin/工具依赖测试全过。
- 真机对照（生产，2026-12-30）：`3471`（SDK36）旧 APK 正常、新 APK Inconsistent event ~101 条；确认旧 APK 修复方向。

## Revisit

1. PR 合入后按顺序激活：`package_tool_asset.py --src <bundle-src> --name aimonkey --version 20261230 --packages-root /mnt/stp-aee/packages`（如未在 PR 前发布）→ `check_script_packages.py --publish --packages-root /mnt/stp-aee/packages` → `POST /api/v1/scripts/scan`；核对 `package_missing` 仅 #3661 存量。
2. 在 P532AA（SDK36）与 V553AA（SDK37）各 1 台做 canary：验证 metrics 中 `aimonkey_variant`/`device_android_sdk` 与设备 `/data/local/tmp/monkey.apk` sha，以及 P532AA 的 `InputDispatcher` 0 真实 Inconsistent event + Activity 切换。
3. 重开 P532AA 四个 Monkey 计划（新 Run 指向 `monkey_resource_push@1.1.4`/`monkey_test@1.2.6`，或由规划者按模板新建）；旧 `aimonkey@20260317`/`20261225` 与旧脚本版本待无在途引用后按 ADR-0051 D5 退役。
4. 后续可补 `monkey_check` 对输入注入失效的检测（`Inconsistent event` 增量 / Activity 切换），闭合 #3938 测试有效性缺口；新 Android 版本只需在新 bundle 版本追加变体，不改选择器代码。
