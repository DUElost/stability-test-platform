# Agent 扫描报表原子落盘与控制面 0 字节防线

Status: implemented
Class: bug-fix

## Decision

2026-12-12/14 P535AA 组合链（PlanRun 2177 / 2205）在中心存储 `/mnt/stp-log/dedup/` 集中出现 5 个 0 字节 `*_org.xls` 残缺报表，导致后续收取与覆盖率判定异常。排查确认 `UploadManager.upload_scan_report()` 直接对目标路径执行非原子 `shutil.copy2` 且未校验源文件非空，而控制面登记路径也未拦截 0 字节文件。

本次在写侧与读侧同时建立防线：
1. **Agent 写侧原子落盘与非空门禁（`backend/agent/upload_manager.py`）**：
   - `upload_scan_report()` 在写盘前校验源文件存在且 `st_size > 0`；0 字节源文件记录 `upload_scan_report_source_empty` 并返回 `None`，不创建目标文件、不写分片清单；
   - `_org.xls` 与 `_members.json` 改经 `_atomic_copy_file()` 先写入同目录隐藏临时文件 `.{name}.tmp.{pid}.{tid}`，best-effort `fsync` 并校验落盘字节数与源文件严格一致后 `os.replace()` 原子切换，异常时清理临时文件，消除 CIFS 中断留下 0 字节或半截文件的窗口。
2. **控制面登记侧 0 字节拦截（`backend/services/dedup_scan.py`）**：
   - `_register_scan_artifacts_from_nfs()` 与 `_register_manifest_artifacts()` 对 `size <= 0` 的 `registerable` 报表一律跳过并输出结构化告警（`scan_artifact_zero_byte_skipped` / `scan_manifest_artifact_zero_byte_skipped`），避免把 0 字节残文件登记进 `plan_run_artifact`。

## Alternatives

- **在 `UploadManager` 中引入 `xlrd` 解析校验 Excel 内容**：否决。`tests/test_excel_dependency_inventory.py` 冻结了 `xlrd`/`xlwt` 生产耦合面，且 Agent 运行环境与部分单测夹具不依赖 `xlrd`；采用纯标准库「源非空 + 隐藏临时文件 + 字节数核对 + `os.replace`」即可彻底堵住 CIFS 0 字节/半截文件根因。

## Verification

- Agent 测试：`.venv/bin/python scripts/run_pytest.py backend/agent/tests/test_upload_manager.py -q`（含 0 字节拒绝、原子替换无残留临时文件、拷贝失败不破坏既有有效目标文件、非空 sidecar 校验）。
- 控制面单测：`.venv/bin/python scripts/run_pytest.py backend/tests/services/test_scan_artifact_zero_byte_guard.py -q`。
- 仓级门禁：`.venv/bin/python scripts/run_gates.py check:quick`。

## Revisit

- 若后续在中心存储仍观测到 `upload_scan_report_source_empty` 告警，说明空文件发生在扫描工具生成侧，应结合 `Start-Log-Scan` v2.1.2 的 `ENOSPC` / `stderr` 日志进一步追查 Agent 本地盘状态。
