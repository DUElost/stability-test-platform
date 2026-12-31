# Agent Note: flash_firmware_unisoc_bsl v1.0.14：重建 NV 分区 `VN\x00\x00` 0x200 头

Status: implemented
Class: feature

## Decision

在 `flash_firmware_unisoc_bsl.py` 的 `merge_unisoc_fixnv` 中，当设备源分区镜像以 512 字节 `VN\x00\x00` flash 头起始时，合并校准/备份 NV 项后不再输出裸 NV payload，而是按 Unisoc FDL2 / DLoader 规范重建 0x200 字节头并零填充至 `0x200 + fixnv_size`：

- `+0x00`：`b"VN\x00\x00"`
- `+0x04`：`fixnv_size`（沿用设备分区头字段，不足时向上 4 KiB 对齐且不少于 `0x100000`）
- `+0x08`：`crc16_sum`（对 `0x200..0x200+fixnv_size` 全量 `uint16_le` 字做 16-bit one's-complement 求和取反，按 `BMError.ini` 规则非零，若为 0 则置 `0xFFFF`）
- `+0x0C`：`(seq + 1) & 0xFFFFFFFF`

登记为 `flash_firmware_unisoc_bsl@1.0.14`。

## Alternatives

1. 仅输出裸 payload 并改由 `spd_dump` 参数或跳过 `l_fixnv1_a`：不可行，PlanRun #2739（`v1.0.13`）已在 3 台金丝雀设备实测全部在 `load_partition: l_fixnv1_a, target: 0xd615c, written: 0xd0000` 处被 FDL2 拒收（`0x00a2` / `END_DATA 0x0084`）。
2. 在 `v1.0.13` 原地修改：违反 ADR-0051 已发布发布单元不可原地修改约束，故升版为 `v1.0.14`。

## Verification

- 对实验室实机导出的 `l_fixnv1_a` 备份样本验证：`dev_raw[:16]` 为 `564e0000 00001000 d9680000 65000000`，`_unisoc_nv_crc16(dev_raw[0x200:0x100200]) == 0x68d9` 完全一致。
- 单元测试：`env -i PATH="$PATH" PYTHONPATH=/tmp/wt-bsl-nv-merge /home/debian13/stability-test-platform/venv/bin/python /tmp/wt-bsl-nv-merge/scripts/run_pytest.py /tmp/wt-bsl-nv-merge/backend/agent/tests/test_flash_firmware_unisoc_bsl.py /tmp/wt-bsl-nv-merge/backend/agent/tests/test_firmware_manifest_b10_u1.py -q` → 全部通过。
- 包与清单门禁：`check_script_packages.py --register flash_firmware_unisoc_bsl 1.0.14`、`check_script_packages.py`、`check_tool_manifest.py --base origin/main`、`check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py --check` 全部通过。
- 待合入后在单台测试机执行 `flash_firmware_unisoc_bsl@1.0.14` 真实 `write_part l_fixnv1_a` 闭环验收。

## Revisit

- 待 `v1.0.14` 合入并完成单机实机 `write_part l_fixnv1_a` 验证后，再评估恢复或批量下发 F 批测试机。
