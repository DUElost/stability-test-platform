# Agent Note: 修复 `flash_firmware` 刷机 verdict 判序——裸 FAIL 子串把成功烧写误判失败（#4367 MOD 放量前置）

Status: implemented
Class: bug-fix

- **日期**：2026-12-07
- **关联**：Refs #4367；PlanRun **2083**（Job 212908，V552AB MOD_V777 canary @ 15.92 `1-5.3.4`）；同形态历史现场 PlanRun **2058**（设备刷后回读已是目标版本而 job FAILED）

## Decision

`_scan_output_for_verdict` 的失败 token 表拆为两级，并把判序从「裸子串优先于 pass」改为
「专用状态码 > pass token > 裸子串」：

1. `_CRITICAL_FAIL_TOKENS`（`S_DA_HANDSHAKE_FAILED`、`S_FT_DOWNLOAD_FAIL`、
   `S_NOT_ENOUGH_STORAGE_SPACE`、`S_FT_FORMAT_FAIL`、`S_FT_GET_DEV_INFO_FAIL`）：
   在 stdout/stderr 任意位置命中即判失败，**保留原 fail-token-wins 契约**——
   11-13 复盘的 SLA/BROM 瞬态与真实烧写中断仍以专用状态码为主要信号；
2. `_PASS_TOKENS` 命中 → 判成功；
3. `_BARE_FAIL_TOKENS`（`FAIL`、`ERROR`）：**仅在无 pass token 时**作为失败信号。

动因：SP Flash Tool V5 抢口窗口会打印良性重试行（PlanRun 2083 实测主机
`/tmp/SP_FT_Logs/SP_FT_Dump_12-07-2026-15-46-09/QT_FLASH_TOOL.log` 的
`open VID device failed!`），旧实现把裸 `FAIL` 与专用状态码同权且优先于 pass token，
导致 attempt 2 已 `exit 0` + 100% 写入 + `All command exec done!` 的成功刷机被误判
`fail token hit: FAIL`——重试环再整机烧写一遍（实际烧写 2 次，NFS/带宽与设备损耗翻倍），
job 终态仍 FAILED 并给设备挂归还欠账。Entel V764 与 MOD V777 用同 DA（`DA_A16_V552AA_BR.bin`）、
同官方 scatter、同工具版本，差异只在每次运行的串口抢口时序，故该误判是**运行态随机命中**，
放量必然复发。不改参数面、不改命令行构造；`max_attempts` 缺省 2 不变。

## Alternatives

1. **整体翻转判序为 pass 优先（裸与专用状态码一起让位）**——否决：`S_FT_DOWNLOAD_FAIL`
   等专用码出现在输出任何位置都代表真实烧写失败，让位 pass 会把半程失败的机器判成成功，
   正是 #3688/#3892 一路 fail-closed 方向的反面。
2. **从失败表里删掉裸 `FAIL`/`ERROR`**——否决：11-13 类瞬态失败（无 pass token、工具
   早退）部分只打通用 `FAIL`/`ERROR` 措辞，删掉会退化为 `no pass token found` 之外的
   判据盲区；保留为「无 pass 时仍算失败」是最小语义变更。
3. **Plan 层 `skip_if_current=true` + 接受双刷与欠账放量**——否决：每台真烧 2 次 +
   96 台全量 FAILED 终态与归还欠账，舰队状态污染不可接受；且 job 态失真会让 #4367
   验收判据无法核对。
4. **原地改 1.4.9**——否决：已发布版本不可变（ADR-0051 D1）。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/test_flash_firmware.py backend/agent/tests/test_flash_firmware_v1319.py -q`：`59 passed`（新增
  `test_bare_fail_does_not_override_pass`（PlanRun 2083 真实 stdout 形态复刻）、
  `test_bare_fail_without_pass_still_fails`（11-13 瞬态形态仍判失败）；
  原 `test_critical_fail_token_overrides_pass` 继续锁专用码优先）。
- `tools/dev/check_script_packages.py --register flash_firmware 1.4.10`：登记成功，
  56 族树与 manifest head 等价校验绿。
- 真机判据复核（合入、发包、scan、Plan 324 重指后）：MOD canary 单刷一次收场，
  `attempts` 长度 1、`verdict=pass token hit: ...`、`post_flash_verify.current ==
  V552AA-HONOR-LX3D-16-261201V777`，设备回 ONLINE 无 Preloader 环。**未完成前本修复
  对线上无效**（脚本不随 hot-update 分发，链 = 登记 → `--publish` → scan → 重指）。

## Revisit

- 若后续某包/DA 组合出现「pass token 与真实半程失败同框」的实例，说明 `S_*` 码集合不完备，
  必须补专用状态码而不是回退判序。
- `flash_firmware_unisoc*` 族若沿用同型 token 扫描，需要按本判序对齐（本次未触碰其树）。
