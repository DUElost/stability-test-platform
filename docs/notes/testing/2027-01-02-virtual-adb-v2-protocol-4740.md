# virtual-adb V2 Go Agent 协议升级与多机复用器（#4740 Unit 1）

Status: implemented
Class: testing

## Decision

升级既有 `tools/stp_selftest/` 内存态虚拟 ADB 协议实现以完整兼容 V2 Go `stp-agent`，新增虚拟进程与崩溃注入控制原语及单进程多机复用器 `v2_mux.py`，同时保持 Phase 1 `tests/test_virtual_adb.py` 零回归与零生产代码改动。

涉及文件（严格遵循 `#4740` Unit 1 白名单）：

- `tools/stp_selftest/state.py`：
  - 拆分 `validate_profile(..., max_devices=10, allow_port=False)`，`load_profile(path, max_devices=10)` 默认维持 10 台上限以兼容 Phase 1 边界测试，显式传 `max_devices=100` 时放宽至 1..100 台/主机；
  - `Device` 新增 `process_args`、`sticky_processes`、`next_pid`、`crash_seq`、`last_crash_ts`、`data_free_kb`（默认 64 GiB）及每设备存储上限配置；`Lab.reboot` 经 `reset_runtime_on_reboot()` 清空 `processes`、`process_args`、`sticky_processes`；
  - `Device.snapshot()` 默认保留全部既有字段并新增 `processes: [{"pid", "name", "args"}]`，`Lab.record()` 传 `include_processes=False` 维持 `events.jsonl` schema=1 与 Phase 1 `samples/{reboot,ignored}.jsonl` 逐键一致；
  - `Lab.control(action, serial, params=None)` 新增 `spawn-process`、`kill-process`、`set-sticky-process`、`clear-sticky-process` 与 `inject-crash` 5 个确定性控制原语；
  - `inject-crash` 对 MTK 生成 `/data/aee_exp/db.<NN>.<TYPE>/{ZZ_INTERNAL,__exp_main.txt,burst_*.bin}` 并追加 10 列 CSV 至 `/data/aee_exp/db_history`；对 UNISOC 生成 `/data/ylog/uniview_exception/<TYPE>.evt_<NNN>/{unievent_info,evt_<NNN>-<ts>.tar.gz,burst_*.bin}`（目录名含 `.` 满足真实 `collector_unisoc.go::isUniviewEventDirName`，附带真实内存生成 `.tar.gz` 通过 `ValidateUniviewArchive` 并即时完成 settle），相同 `(event_type, package)` 跨设备产出一致的 `issue_signature`。
- `tools/stp_selftest/shell.py` & `tools/stp_selftest/sync.py`：
  - 精确白名单覆盖 `telemetry.ADBProber` 的 `batchedProbeScript`、`logfunnel.ProbeDeviceMetadata` 的 `printf` 探针、`engine` 全部 6 项 `builtin:*`（`sync_device_time`、`df -k /data`、`getprop sys.boot_completed`、`ps -A -o PID,ARGS ...`、`kill -(TERM|KILL)`、`am force-stop` 含 `sticky_processes` 拒杀）与窄白名单 `ls -1p`（仅允许 `/data/ylog/uniview_exception`、`/data/aee_exp`、`/data/vendor/aee_exp` 及安全子路径，拒绝 `..`）；未知或拼接注入命令一律记入 `coverage_gap` 并返回 exit 127；
  - `sync.py` 扩展 `DIRECTORIES` 包含 `/data/aee_exp`、`/data/vendor`、`/data/vendor/aee_exp`、`/data/ylog`、`/data/ylog/uniview_exception`，维持默认 `MAX_FILE=8 MiB`、`MAX_TOTAL=32 MiB`、`MAX_FILES=512` 约束。
- `tools/stp_selftest/__main__.py`：`handle_control`、`request` 与 `control` 子命令兼容既有 3 参协议并新增可选 `params` / `--params-json`。
- `tools/stp_selftest/v2_mux.py`：单进程 asyncio 多机复用器（`1..150` 逻辑主机 × `1..100` 设备/主机），全局校验主机名、非零端口与跨主机 `serial` 唯一，独立绑定回环端口与 `<run_dir>/<host>/{control.sock,events.jsonl}`，就绪输出单行 `mux_started` JSON，`SIGTERM`/`SIGINT` 优雅关闭并清理套接字与记录 `stopped`；导出 `run_mux`、`status`、`stop`、`control_host` 供 Unit 2 直接复用。
- `tests/test_virtual_adb_v2.py` 与 `agent-go/internal/adb/virtual_adb_v2_test.go`：Python 全协议/安全负例/`10×25=250` 多机复用单测，以及真实 Go `adb.Client` + `telemetry.ADBProber` + `engine.DefaultStepExecutor` + `logfunnel` MTK/UNISOC Collector 跨端互通测试（断言 `status.gaps == 0`）。

## Alternatives

1. **UNISOC 崩溃目录使用无点号名称 `evt_<NN>_<TYPE>` 且不生成 `.tar.gz`**：实读 `agent-go/internal/logfunnel/collector_unisoc.go:948` 确认生产 `isUniviewEventDirName` 强制要求目录名含 `.`（`{Type}.{event_id}`），且 `archive_validate_unisoc.go:433` 在默认 20s `ArchiveSettleWindow` 下会阻塞无有效 `.tar.gz` 的目录发射。若按无点号命名，真实 Go UNISOC collector 将静默忽略虚拟崩溃目录，或迫使修改 `agent-go/` 生产代码（违反 Unit 1 退回条件）。因此改用与真实 UNISOC 一致的 `<TYPE>.evt_<NNN>` 并在内存中生成极简有效 `.tar.gz`，零修改 `agent-go/` 生产代码即在默认 20s settle 窗口内即时通过校验。
2. **直接把 `processes` 写入 `Lab.record()` 的 `events.jsonl` 字段**：会破坏 `tests/test_virtual_adb.py::test_boot_evidence_is_not_a_command_counter` 对 `samples/{reboot,ignored}.jsonl` 逐键相等断言。改用 `Device.snapshot(include_processes=True)` 默认带 `processes`（满足 `status` 与 `snapshot()` 契约）、`Lab.record()` 显式传 `include_processes=False`，零回归保留 Phase 1 事件 schema=1。
3. **每台虚拟主机拉起独立 Python 进程**：在 50–150 主机压测规模下将消耗数 GB Python RSS 并放大启动/回收延迟；改为单进程 asyncio `v2_mux.py` 复用全部监听端口与控制套接字，250–2,500 台虚拟设备仅占用极低内存。

## Verification

- Python 隔离单测（经内存硬顶 runner）：
  - `./scripts/project_python.sh scripts/run_pytest.py -q tests/test_virtual_adb.py tests/test_virtual_adb_v2.py`
  - `./scripts/project_python.sh scripts/run_pytest.py -q tests/test_stp_selftest_*.py`
- Go 跨端真实互通与竞态检查：
  - `cd agent-go && go vet ./... && go test -race -count=1 ./internal/adb ./internal/telemetry ./internal/engine ./internal/logfunnel`
- 可逆变异自证：
  - 临时禁用 `shell.py` 的 `ADB_PROBER_SCRIPT` 匹配，运行 `go test -race -count=1 -run TestVirtualADBV2Interop ./internal/adb` 立即失败（`unexpected MTK probe result`）；恢复后转绿；
  - 临时篡改 `state.py` MTK `ZZ_INTERNAL` 第 8 列包名，运行同一 Go 测试立即失败（`MTK cross-device IssueSignature mismatch`）；恢复后转绿。
- 静态门禁：
  - `./scripts/project_python.sh tools/dev/check_inner_imports.py`
  - `./scripts/project_python.sh scripts/run_gates.py check:quick`

## Revisit

- 若未来 `agent-go/internal/telemetry/probe.go`、`agent-go/internal/engine/actions.go` 或 `agent-go/internal/logfunnel/` 修改 ADB shell 探针字面量或新增 `builtin:*` 命令，`TestVirtualADBV2Interop` 的 `status.gaps == 0` 断言将第一时间暴露漂移，届时同步更新 `tools/stp_selftest/shell.py` 白名单即可。
- 若后续 `v2_mux.py` 压测需要突破单机 `150` 主机或 `100` 设备/主机上限，需同步复核文件描述符上限（每主机约 3 FD）与事件日志磁盘 I/O。
