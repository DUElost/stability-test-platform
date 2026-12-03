# Agent Note：设备页批量静音 / 取消静音（`device_silence`）

Status: implemented
Class: feature

## Decision

在 `/devices` 批量「更多操作」中增加「设备静音 / 取消静音」，实现路径对齐
`bulk-skip-oobe`：新建脚本族 `device_silence@1.0.0`（配方来自
`silence_android.yml`），控制面 `POST /devices/bulk-silence` 选取最新已启用包，
经 Agent 白名单 control `set_device_silence` 按串号并发执行。BUSY 设备不跳过
（Monkey 长稳现场需要静音）。取消静音用同一脚本 `enabled=false` 恢复中档音量，
不发送 `KEYCODE_VOLUME_MUTE`（避免 toggle 误伤）。

## Alternatives

1. **像滑动留痕一样把 ADB 写死在 `control_handler`**：配方更长且会随机型演进，
   拒绝——应走脚本版本通道（ADR-0051）。
2. **拆 `device_silence` / `device_unsilence` 两个族**：重复打包与扫描成本更高；
   用 `enabled` 参数即可，参数变更走新版本。
3. **BUSY 跳过（照抄 oobe_skip）**：与现场诉求冲突（正在跑 Monkey 的机正是要静音的），
   故静音入口允许 BUSY。

## Verification

- `python tools/dev/check_script_packages.py`（含 `device_silence@1.0.0` 登记）
- `python scripts/run_pytest.py backend/tests/api/test_devices_bulk_silence.py backend/agent/tests/test_device_silence_v100.py backend/agent/tests/test_control_handler_736.py -q`
- 前端：`DeviceBulkActionBar` / `DevicesPage` / `timeouts` 相关 vitest
- `python scripts/run_gates.py check:quick`
- 合入后：`--publish` 发包 → `POST /scripts/scan` 启用 → Agent 拉包后方可在设备页使用

## Revisit

- 取消静音恢复音量（RING/MUSIC/NOTIFICATION=8、ALARM=7）若与产线偏好不符，发新版本调整。
- DeskClock pref 在无 root / 权限受限机型上若长期 `timer_silent_fail`，考虑降级为 warn 不失败，或改用 settings 路径。
- 若需 Plan 步骤复用，可直接 pin `script:device_silence`；设备页快捷入口保持独立 control。
