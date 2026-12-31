# Agent Note: flash_firmware_unisoc_bsl v1.0.15 + spd_dump 20261231：修复 NV 分区写入 `0x008a` 与 `0x00a2`/`0x0084`

Status: implemented
Class: bug-fix

## Decision

通过反汇编目标机同版 `lk-fdl2-sign.bin` 与官方 `DLoader`，定位到此前两轮真机金丝雀失败的精确指令级根因：

1. **为什么 `v1.0.14` 在 `START_DATA` 报 `0x008a`（`BSL_REP_DOWN_SIZE_ERROR`）**：
   - `dl_download_start`（`code+0x2fb50`）强制校验上传长度 `<= FIXNV_SIZE`（`0x100000`），超出即打印 `size(0x%llx) beyond FIXNV_SIZE:0x%x !` 并返回 `operate_result = 7` → `0x008a`。
   - `dl_write_nv_img`（`code+0x2e6e0`）**由 FDL2 自身构建 0x200 字节 `VN\x00\x00` 分区头**（`magic=0x4e56`、`len=size`、`checksum=crc16_sum(buf, size)`、`version=0x65`），并将头与 payload 一并写入主备分区（如 `l_fixnv1_a` / `l_fixnv2_a`）。`v1.0.14` 预置 0x200 头并零填充到 `0x100000`（总长 `0x100200`）直接触发超限拒绝。
2. **为什么 `v1.0.13` 在末块 `MIDST_DATA`（`written: 0xd0000`）报 `0x00a2`、后续 `END_DATA` 报 `0x0084`**：
   - `parse_start_data_pkt`（`code+0x2a204`）仅在 `BSL_CMD_START_DATA` 载荷长度 `> 0x4c`（即 80 字节 `0x50`：`name[36]` + `size_le32` + `checksum_le32`）时读取 `checksum`；76 字节载荷下 `checksum` 为 `0`。
   - `dl_download_midst` 在末块收齐后调用 `dl_download_flush_data`（`code+0x2ee00`）→ `verify_nv_checksum`（`code+0x2e5c8`），对全部已接收字节求和（`code+0x30a20`）并与 `uint32(START_DATA.checksum)` 比对；`spd_dump@20261119` 的 `write_part` 仅发 76 字节载荷，导致比对必败并打印 `Verify NV image fail`，返回 `operate_result = 8` → `0x00a2`，随后 `END_DATA` 报 `0x0084`。

修复方案（按 ADR-0051 append-only 升版，不改写已发布的 `1.0.14` / `20261119`）：

1. **`spd_dump@20261231`**（确定性归档 `package_sha256: 011cff1d65b64c539d6b499e0d80a35c5fd5fec20c5c129e8de87870db1d2843`，`GLIBC` 最高依赖 `GLIBC_2.34`）：
   - 将源码 `_GNU_SOURCE` 调整为 `_DEFAULT_SOURCE`，避免 Debian 13 编译引入 `GLIBC_2.38`（`__isoc23_*`）破坏 Ubuntu 22.04 主机兼容性；
   - 新增 `write_nv <partition> <file>` 子命令（校验文件非空、`<= 64 MiB` 且为偶数长度，计算 `uint32` 字节和并发送 80 字节 `BSL_CMD_START_DATA` 载荷，随后按 `blk_size` 分块 `MIDST_DATA` 并 `END_DATA` 收尾）。
2. **`flash_firmware_unisoc_bsl@1.0.15`**：
   - `merge_unisoc_fixnv` 移除 `_unisoc_nv_crc16` 与 `0x200` `VN\x00\x00` 头重建及 `0x100000` 填充，恢复输出裸合并 NV payload（同时在 `merge_stats` 中记录 `nv_bytes` 与 `nv_checksum` 便于真机验收对账）；
   - `build_spd_dump_args` 对合并 NV 目标改发 `write_nv <nv_part> <merged_path>`（其余分区含 `userdata` 保持 `write_part`）；
   - `capabilities.json` 的 `requires_tools.spd_dump.version` 升为 `"20261231"`。

## Alternatives

1. 仅移除 `v1.0.14` 的 `0x200` 头、继续复用 `spd_dump@20261119` `write_part`：不可行，等同于 `v1.0.13`，仍因缺少 `START_DATA` 4 字节 checksum 在末块报 `0x00a2` / `0x0084`。
2. 把 `0x100000` 改为 `0x100000 - 0x200` 后仍预置 `0x200` 头：错误，FDL2 `dl_write_nv_img` 会再次写入一层 `0x200` 头，且仍缺 `START_DATA` checksum。
3. 在 Python 侧绕过 `spd_dump` 单独发 `BSL_CMD_START_DATA`：不可行，无法安全跨进程复用同一 libusb 下载会话。

## Verification

- **FDL2 与 DLoader 静态对账**：在 `lk-fdl2-sign.bin`（`code+0x2a204`、`0x2e5c8`、`0x2e6e0`、`0x2fb50`、`0x30a20`、错误表 `code+0xd5050`）与 `DLoader`（`DoNVCheckSum`、`StartData`）完成逐指令核对。
- **`spd_dump@20261231` 模拟线协议验证**：编译无警告、动态符号最高 `GLIBC_2.34`；以真实 `qogirl6_pubcp_exLNA_customer_nvitem.bin` 验证 `load_nv_partition` 输出 `BSL_CMD_START_DATA`（80 字节、`len=0xd615c`、`checksum=0x01f537f1`）、27 个 `MIDST_DATA` 分块（前 26 块为 `0xd0000`，第 27 块为 `0x615c`）及 `END_DATA`，并验证空文件与奇数长度被拒绝。
- **单测与门禁**：`test_flash_firmware_unisoc_bsl.py`、`test_firmware_manifest_b10_u1.py`、`tests/test_pipeline_template_script_pins_2865.py`、`tests/test_agent_clock_stub_guard_3202.py` 以及 `check_script_packages.py`、`check_tool_manifest.py --base origin/main`、`check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py --check`、`ruff` 结果见 PR 正文。

## Revisit

- 本 PR 合入 `main` 后，需同步执行：
  1. 将 `spd_dump@20261231` 归档包发布至站点包源 `packages/spd_dump/20261231.tar.gz`；
  2. 发布 `flash_firmware_unisoc_bsl@1.0.15` 并触发 `POST /api/v1/scripts/scan`；
  3. 预热目标主机 `tools_cache` 后，先将处于 `1782:4d00` 下载态的测试机复位恢复，再执行单机金丝雀验证 `write_nv l_fixnv1_a` 全链路闭环及冷启动后零 kernel crash，通过后再考虑模板 pin 追平与批量放量。
