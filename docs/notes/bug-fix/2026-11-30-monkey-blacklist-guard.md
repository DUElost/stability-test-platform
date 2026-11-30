# Monkey `blacklist.txt` 防误删保护与 `monkey_check` 自愈/判死

Status: implemented
Class: bug-fix

## Decision

在 `INFINIX-X6728` Monkey 7 天压测（PlanRun `1754`）巡检中，发现 `dev=888`（`146624055A000030`）、`dev=920`（`146624053J000039`）等 5 台设备在运行 2–4 天后陆续丢失 `/sdcard/blacklist.txt`。经实机复核：

- `/sdcard/blacklist.txt` 位于用户态可读写的共享存储根目录，而 `blacklist.txt` 未屏蔽传音文件管理/清理应用（`com.transsion.filemanagerx`、`com.transsion.phonemaster`、`com.transsion.phonemanager`），Monkey 随机点击清理界面后删除了 `/sdcard/blacklist.txt`（实机 `usagestats` 与 `/sdcard/.trashBin_File/tran_bin_db` 均命中删除清理留痕）。
- 只要设备侧 Monkey 进程后续触发重拉，`/data/local/tmp/aim` 传入 `--pkg-blacklist-file /sdcard/blacklist.txt` 即因 `FileNotFoundException: /sdcard/blacklist.txt (ENOENT)` 秒退 `RC=255`；外层 `MonkeyTest.sh` 看门狗每 `600s` 无脑重试而 `monkey_check` 仅因 `watchdog_alive=true` 恒返回 `success=True`，导致 `dev=888` 连续空转 `142+` 轮却假绿不告警。

因此按三点最小方案同时封堵：

1. **`monkey_resource_push@1.1.2` 与 `monkey_test@1.2.4`**：除保留 `/sdcard/blacklist.txt` 兼容副本外，将主副本写入 root 仅 `644` 只读路径 `/data/local/tmp/blacklist.txt`（用户态清理软件无权删除，同时无需将 OEM 应用加入黑名单而保留其测试覆盖），并在推送 `MonkeyTest.sh` 后将脚本内 `--pkg-blacklist-file` 路径统一切到 `/data/local/tmp/blacklist.txt`。
2. **`monkey_check@2.0.5`**：当 `watchdog_alive=true` 但 `monkey_alive=false` 时，主动核查 `/data/local/tmp/blacklist.txt` 与 `/sdcard/blacklist.txt`，缺失时从保留副本或宿主机资源包自动补回并立即重拉看门狗；同时以 `STP_JOB_ID + serial` 追踪连续无 Monkey 存活时长，达到 `max_monkey_dead_seconds`（默认 `1800s`，`0` 可关闭）后输出 `patrol_fail=true` 终止作业。
3. **模板守卫同步**：同步将 [monkey.json](../../../backend/schemas/pipeline_templates/monkey.json) 与 [monkey_watcher_patrol.json](../../../backend/schemas/pipeline_templates/monkey_watcher_patrol.json) 的步骤 pin 升级至 `monkey_resource_push@1.1.2` 与 `monkey_check@2.0.5`。

## Alternatives

- **将 `com.transsion.filemanagerx` / `phonemaster` 直接写入 `blacklist.txt`**：会导致传音系统文件管理与手机管家退出 Monkey 压测覆盖，漏检这类系统应用自身崩溃；下沉黑名单至 `/data/local/tmp/blacklist.txt` 可在不缩小测试覆盖的前提下根除误删。
- **仅修复 `monkey_check` 而不改推送路径**：无法防止长稳中途被删文件引发重拉失败与中断窗口。

## Verification

- 定向 pytest：`backend/agent/tests/test_monkey_blacklist_guard.py`、`backend/agent/tests/test_monkey_watchdog_chain_809.py`、`backend/agent/tests/test_offline_fail_patrol.py`、`tests/test_pipeline_template_script_pins_2865.py`、`tests/test_template_step_timeout_vs_script_budget.py`、`backend/tests/api/test_pipeline_templates_stages.py`。
- 包与门禁：`tools/dev/check_script_packages.py`、`tools/dev/check_tool_manifest.py --base origin/main`、`scripts/run_gates.py check:quick --base origin/main`。

## Revisit

- PR 合入 `main` 并发布控制面后，执行 `--publish --packages-root /mnt/stp-aee/packages` 与 `POST /api/v1/scripts/scan` 使 `1.1.2` / `1.2.4` / `2.0.5` 在站点生效。
