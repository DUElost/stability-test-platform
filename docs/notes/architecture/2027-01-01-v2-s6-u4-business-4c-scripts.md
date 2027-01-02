# V2-S6 U4：三项 Stage 4C 业务脚本（ADR-0051 入库）、跨子进程离线测试与 Skill 范例

Status: implemented
Class: architecture
Date: 2027-01-01
Requirement: `V2-S6`（`#4767` v1.2 / `#4771`）；来源构想 `#4523`
Related ADRs: [ADR-0051](../../adr/ADR-0051-release-unit-and-content-addressing.md), [ADR-0058](../../adr/ADR-0058-planned-batch-execution.md), [ADR-0059](../../adr/ADR-0059-contract-and-sop-writing-conventions.md), [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)

- **底座声明（ADR-0058 D13.2）**：本单元仍属「底座就绪（用户诉求未交付）」。U4 合入只交付三项 4C 业务脚本源码树、manifest 1.0.0 登记、离线测试与 Skill 范例；须整批 U1–U4 合入并在 `15.201` 同基线部署、发包与 scan 后由独立验收面执行 L4。
- **前置**：开工时 `origin/main` 为 `3398e122b`（含 U1 `#4772` 合并 `8e9ff5410`、U2 `#4773` 合并 `c2037de06`、U3 `#4774` 合并 `3398e122b`）；已查开放 PR 与 `ai_work.py status --risk` 无 U4 scope 重叠，并 `declare v2-s6-u4-4771`（`issues=['4771']`）。
- **零侵入边界**：严格只新建三项脚本族树、追加 `tool_manifest.json` 三条 `kind="script"` 1.0.0 条目、新建 `backend/agent/tests/test_custom_4c_scripts.py`、更新 `.claude/skills/v2-plan-trigger/SKILL.md` 与本 Note；零改既有脚本/manifest 条目/控制面/Go 源码。

## Decision

1. **三项纯标准库族树（`backend/agent/scripts/custom_*`，ADR-0051 无 `v1.0.0/` 目录）**：
   - `custom_freeze_recovery/{custom_freeze_recovery.py,capabilities.json}`、`custom_memleak_monitor/{...}`、`custom_layer_leak_monitor/{...}`；三个 `capabilities.json` 均为 `{"capabilities": []}`。
   - 三份脚本各自自包含，仅 import Python 标准库（`hashlib/json/os/re/shutil/subprocess/sys/tempfile/time/datetime/pathlib`），不 import `backend.*`、不依赖仓库源码路径、不使用 `__file__`、不使用 `shell=True`、不调用设备端 `awk`；全部外部调用经 `subprocess.run(argv_list, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=...)`。
   - 参数优先读 `STP_PARAMS_FILE`（JSON 对象），缺失/不可读/非法时回退 `STP_STEP_PARAMS`；识别 `STP_DEVICE_SERIAL`（`^[A-Za-z0-9._:-]+$`）、`STP_ADB_PATH`（默认 `adb`）、`STP_ADB_ADDR`（`host:port` → `-H host -P port`；`:port`/`port` → `-P port`，端口 1..65535）、`STP_JOB_ID`、`STP_EXECUTION_EPOCH`、`STP_STEP_ID`、`STP_LOG_DIR`、`STP_CUSTOM_ARTIFACT_DIR`（缺省按 Go `ensureJobLogDir`/`ResolveCustom4CDir` 同构回退）。
   - 进程/包名参数（`target_package`）严格校验 `^[A-Za-z0-9._]+$`；注入型参数或畸形 `STP_ADB_ADDR`/`STP_DEVICE_SERIAL` 直接 `decision="invalid_param"`、exit 1 且零外部命令执行。
   - 输出协议：所有正常/跳过/未命中/冷却/容错降级拍 exit 0，stdout 末行 `__STP_RESULT__:{"success": true, "message": "...", "metrics": {"decision": "..."}}`；`ParamError` 与未预期异常输出 `success=false` 并 exit 1。
2. **通用跨 tick 原子状态与产物/IPC 规范**：
   - 状态路径 `$STP_LOG_DIR/.custom_4c_state/<script>_<step_key>.json`，`step_key` 逐字节复刻 Go `engine.SafeCustom4CStepKey`（`[A-Za-z0-9_-]{1,32}_<sha256(step_id)[:8]>`，字节级替换非安全字节、首尾 `_-` 裁剪、空前缀回退 `step`）；与 Go 共享向量 `s4c-freeze` → `s4c-freeze_4cc7f758` 对拍通过。状态绝不写入 `$STP_CUSTOM_ARTIFACT_DIR`，损坏 JSON 自动重置干净初始态。
   - 状态/产物原子写：同目录 `mkstemp(prefix=".<name>.", suffix=".tmp")` + `flush`/`os.fsync` + `os.replace` + 目录 `fsync`，异常路径 `unlink` 临时件；产物结束后不留点文件与 `.tmp/.part/.new`。冷却/峰值水位仅在产物落盘成功后推进。
   - IPC 事件仅写 `$STP_LOG_DIR/custom_4c_events.jsonl`（`O_APPEND` + `fsync`，写前 `>2MiB` 以 `os.replace` 轮转到 `.1`），单行 JSON 键严格为 `ts_unix_ms`/`step_id`/`event`/`detail`；绝不写入产物目录。
3. **`custom_freeze_recovery@1.0.0`**：
   - 参数 `confirm_count=3`（1..20）、`cooldown_seconds=300`（0..604800）、`allow_root_fallback=false`、`target_package="com.android.systemui"`。
   - 前置 `getprop sys.boot_completed == "1"`，未就绪 `decision="boot_not_completed"` 并清零连续计数；卡态双判据为 `dumpsys window` 含 `NotificationShade` 且 `dumpsys activity service <pkg>` 匹配 `\bmQsExpanded\s*=\s*true\b`，任一命令失败/超时/输出缺失一律 `stuck=false`（`not_stuck` 清零连续计数）。
   - 连续达 `confirm_count` 且过冷却后：`id -u` 校验 root；非 root 仅 `allow_root_fallback=true` 时执行宿主 `adb root` 并轮询回退，否则 `root_unavailable` 不杀；按 `pidof`（缺失回退 `ps -A` 精确匹配进程名）取精确 PID，执行 `kill -TERM <pid>`（不出现 `am crash`/SIGABRT/SIGKILL/`-9`/`-6`），轮询新 PID 重起（上限 8s，0.2s 间隔）。
   - 零崩溃/AEE 核验：`ro.board.platform`/`ro.hardware`/`ro.product.*` 判定平台；MTK 的 `/data/aee_exp/db_history` 与 `/data/vendor/aee_exp/db_history` 按普通文本文件直接 `cat <path>` 读取（不前置 `[ -e ]` 判断，避免父目录 Permission denied 被误判为文件缺失），基线快照记录行序列/行计数/内容长度/SHA-256，重启后比较新增非空行（覆盖追加行、相同内容再次追加与尾部新行，哈希变化至少计 1），`No such file or directory` 视为空内容，Permission denied 或其他非零错误置 `unverified`；MTK `/data/aee_exp` 与 UNISOC `/data/ylog/uniview_exception`、`/data/ylog/uniview_event` 按目录成员集合比较（不触碰 `/data/ylog/ap`）；DropBox 仅统计标签含 `crash`/`anr`/`tombstone` 的条目（`system_app_strictmode` 等非崩溃标签忽略）；任一文件/目录不可读或 DropBox 读取失败 → `aee_verify_status="unverified"`，否则 `verified` 或 `crash_detected`。
   - 自愈尝试后写 IPC 与归档产物 `$STP_CUSTOM_ARTIFACT_DIR/freeze_recovery_events.jsonl`（事件 `systemui_restarted`，`detail="<old_pid>-><new_pid>"`；超时事件 `systemui_restart_timeout`）；仅两份事件均落盘成功后推进 `last_recovery_at` 与 `recovery_count` 并清零连续计数，否则 `artifact_write_failed`/`ipc_write_failed` 不推进冷却。
4. **`custom_memleak_monitor@1.0.0`**（典型 `timeout_seconds=600`）：
   - 严格对齐 automation-toolkit v13（Owner `8251615848` 无日抓取上限）：`system_server`（meminfo 名 `system`，上限 `dalvik.vm.heapsize`）+ Apps `com.android.launcher3`/`com.android.systemui`/`com.android.settings`（上限 `dalvik.vm.heapgrowthlimit`，读不到回退 512MB）。
   - 四路触发：① L1/L2 上穿（`tier1_pct=85`/`tier2_pct=95`，`reset_pct=35` 回落复位；`ignore_cooldown=True, gate_repeat=False`，抬峰）；② Logcat 早信号（正则 `Waiting for a blocking GC|Clamp target GC heap|Throwing OutOfMemoryError|am_low_memory|LOW MEMORY`：`system_server` 冷却 `ss_early_cooldown_seconds=600`；Apps 需 Heap ≥ `early_signal_min_pct=60%` 且过 `app_cooldown_seconds=1800`；两者 `gate_repeat=True`，须较上次抓拍峰值净增 ≥ `repeat_gain_pp=5.0pp`，命中抬峰）；③ RSS 兜底 ≥ `rss_threshold_kb=1000000`（`system_server` 冷却 `ss_rss_cooldown_seconds=7200`，Apps 冷却 `app_cooldown_seconds`；`gate_repeat=False`，不抬 Java 峰值）；无日上限。`effective_reset = min(reset_pct, tier1_pct)` 兼容 L4 `tier1_pct=5` 低阈值场景，同时默认 35% 与 v13 逐拍行为一致。
   - 解析方言：`dumpsys meminfo` 动态表头定位 `Pss Total`/`Rss Total` 列（兼容双行表头、横线对齐与 2+ 空格单行表头；缺 `Rss Total` 回退 `Pss Total`），`Dalvik Heap` 取 `max(Pss, Rss)`；`Total RSS by process:` 兼容千分位逗号与 ` / activities` 后缀；`df -k /data` 按表头动态定位 `Available` 列（1K 块换算 MB）。
   - 抓取闭环：双盘守卫（设备 `/data` 可用 ≥ `device_min_free_mb=1024` MB 且主机产物盘 ≥ `host_min_free_mb=2048` MB，解析失败 fail-closed）；`system_server` 经 `pidof system_server` 取 pid 执行 `am dumpheap <pid>`（Apps 用包名），临时路径 `/data/local/tmp/stp_leak_<job>_<epoch>_<ts>_<pid>.hprof`；1s 间隔 `stat -c %s` 连续 3 次 >0 且相等 → `adb pull` 至 `$STP_CUSTOM_ARTIFACT_DIR/.leak_<proc>_<ts>.hprof.tmp` → 校验字节数与 `JAVA PROFILE` 文件头 → `fsync` + `os.replace` 为 `leak_<proc>_<ts>.hprof`；`finally` 删除设备端临时文件与本地临时件；历史 `stp_leak_*.hprof` 仅清理设备 `mtime > 2h` 且二次采样大小不变者。
   - 4 条追加曲线（原子读改写临时件替换）：`meminfo_heap.txt`（system_server）、`meminfo_heap_launcher.txt`（launcher3）、`meminfo_heap_apps.txt`（systemui/settings，每行含 `proc=<name>`）、`meminfo_rss_top.txt`（system/launcher/systemui/settings 汇总）；每行均带 `systemui_restarted_by_4c=<0|1>` 与 `systemui_pid_changed=<0|1>` 双标注，前者消费 `$STP_LOG_DIR/custom_4c_events.jsonl` 中 `ts_unix_ms` 更新的 `systemui_restarted` 事件，后者比较跨拍 `pidof com.android.systemui`。
5. **`custom_layer_leak_monitor@1.0.0`**：
   - 参数 `layer_threshold=3500`、`cooldown_seconds=300`、`layer_growth_delta=200`；解析 `dumpsys SurfaceFlinger --list`（空行剔除；含 `RequestedLayerState{...}` 时按记录数计层、其余行按 1 层计）与 `dumpsys window windows`（空/失败回退 `dumpsys window`，计数 `^\s+Window\b`）；每拍原子追加 `surfaceflinger_layers.txt`。
   - 触发需 `layers >= layer_threshold`、过冷却、且首次无基线或较上次抓拍基线增量 `>= layer_growth_delta`（否则 `below_threshold`/`cooldown`/`growth_below_delta`）；命中时在点前缀临时目录 `.layer_snap_*.tmp` 写齐恰好 11 文件（`sflist.txt`、`sf_full.txt`、`windows.txt`、`meminfo_proc.txt`= `cat /proc/meminfo`、`df_data.txt`、`meminfo_system.txt`、`meminfo_com.android.launcher3.txt`、`meminfo_com.android.systemui.txt`、`meminfo_com.android.settings.txt`、`logcat_tail.txt`、`meta.txt`），目标进程缺失（`No process found`）或命令失败/空输出写入 `# ...` 注释占位，逐文件 `fsync` 后 `os.rename` 原子落盘为 `layer_snap_<YYYYMMDD_HHMMSS>/`；失败时清理临时目录，无 `.tmp` 残留；成功才推进 `last_snap_at`/`last_snap_layers`/`snapshot_count`。
6. **ADR-0051 登记与 Skill 范例**：
   - 先 `git add` 三族树使 `git ls-files` 成员确定，再依次 `check_script_packages.py --register <name> 1.0.0`：登记 `custom_freeze_recovery@1.0.0`（第 2 轮 R1 修复后重登记 sha `daee3aa8e18f...`）、`custom_layer_leak_monitor@1.0.0`（sha `b6b8c7f99d56...`）、`custom_memleak_monitor@1.0.0`（sha `dba16ca8ef02...`），三条均为 `kind="script"`、`python:null`、`retired:false`，`tool_manifest.json` 相对 `origin/main` 仅追加 39 行、未改任何既有条目。
   - `.claude/skills/v2-plan-trigger/SKILL.md` 第三节新增「Stage 4C 自定义脚本并行挂接规范与声明式范例」：按 ADR-0059 写作约定给出 `action_version` 显式要求、`non_fatal: true`、`interval_seconds`（10..86400）/`timeout_seconds`（5..1800）边界、>8 步骤 422、`code="custom_4c"` 确认项、三项脚本关键参数表，以及含 `WORKFLOW_STAGE_LOOP_4C_CUSTOM` 三步骤的可参照 `mode="declarative"` JSON 范例（含 `confirm_count`、`tier1_pct`、`app_cooldown_seconds`、`layer_threshold`）。

## Alternatives

- **把跨 tick 状态写进 `$STP_CUSTOM_ARTIFACT_DIR` 或进程外临时文件**：产物目录会被 4C 同步原样上传对象存储（14d TTL）并暴露给用户下载，状态与用户产物混面会泄漏内部水位且污染桶；`STP_LOG_DIR` 是同 `(job_id, epoch)` 共享且不入桶的 IPC 根，独立 `.custom_4c_state/` 与 `custom_4c_events.jsonl` 隔离。
- **用 `dumpsys statusbar` 判断 QS 展开**：15.201 Spike 实测该输出无 `mQsExpanded` 字段，实际字段在 `dumpsys activity service com.android.systemui`；沿用 statusbar 会恒判未卡死、自愈永不触发。
- **杀 systemui 用 `am crash`/SIGKILL 或 `dumpsys` 关键字匹配 PID**：前者会制造真实 crash/ANR 与 AEE 记录，违背零崩溃核验；后者可能误杀无关进程；只用 `pidof`/`ps -A` 精确 PID 的 `kill -TERM`。
- **UNISOC 连带扫描 `/data/ylog/ap` 或把 DropBox 全标签计为崩溃**：`/data/ylog/ap` 可达 4.1GB、单拍扫描会拖垮 4C 周期；全标签会把 `system_app_strictmode` 等非崩溃条目误判为自愈致崩（Spike 实测自愈后恰增 1 条该标签），故按平台白名单目录与 crash/ANR/tombstone 标签子集核验。
- **把 MTK `db_history` 当作目录用 `ls -1A` 比较成员集合**（第 1 轮复核 R1）：`db_history` 是累积普通文本文件，新增崩溃记录只追加内容、不改变目录项，按目录比较会错误报告 `verified`；故按 `cat` 文本内容比较行序列/长度/哈希，并用 `No such file or directory` 与 `Permission denied` 区分空内容与 `unverified`。
- **memleak 按日重置峰值（v13 `last_dump_pct_by_day`）或执行才会因 reset 线阻断低 `tier1_pct`**：Owner 已裁定无日抓取上限，峰值水位跨拍持久；`effective_reset=min(reset_pct, tier1_pct)` 保证 L4 低阈值 `tier1_pct=5` 在真实堆占比下首拍可触发且后续不重复触发，同时默认参数保持 v13 的 35% 复位语义。
- **hprof 直接 `adb pull` 到最终文件名或同步 `os.replace` 前不校验**：半截/非 hprof 文件会被 `UploadFileRaw` 按正式产物入桶；必须先点前缀 `.tmp` 拉取、校验稳定字节数与 `JAVA PROFILE` 头、`fsync` 后 `os.replace`，并在 `finally` 删除设备端 `/data/local/tmp/stp_leak_*` 防止占满 `/data`。
- **图层快照边写产物目录边采集**：半成品目录会被同步 walker 看到并上传不完整快照；改为点前缀临时目录写满 11 文件校验集合后原子改名，缺进程用注释占位保证上传面恒为 11 文件。

## Verification

实际运行（worktree 为主检出 `/home/debian13/stability-test-platform`，分支 `feat/v2-s6-u4-business-4c-scripts`，基于 `origin/main@3398e122b`）：

1. **契约单测（真实子进程 + 脱敏 fake `adb`）**：
   - `.venv/bin/python scripts/run_pytest.py backend/agent/tests/test_custom_4c_scripts.py tests/test_adr0051_phase2a.py -q`：PASS（第 1 轮 45 passed；第 2 轮 R1 回归补齐后 `52 passed in 65.75s`，含新增 34 例与 ADR-0051 既有 18 例）。
   - 覆盖：freeze 3 拍消抖/中途恢复清零/冷却抑制/`kill -TERM`（断言无 `am crash`/`-9`/`-6`）/`activity service` 方言/MTK+UNISOC 零崩溃（`db_history` 追加行与相同内容再追加/尾部新行、`cat` ENOENT 视为空内容、`cat`/`ls` Permission denied→`unverified`、忽略 `system_app_strictmode`、目录成员增量）/非 root 默认拒杀与 `adb root` opt-in/`STP_PARAMS_FILE` 优先/`STP_ADB_ADDR` 三形态/注入拒绝/状态损坏自愈；memleak L1/L2 抬峰与 35% 复位、Logcat 早信号 600s 与 `app_cooldown_seconds`、`≥5pp` 净增门、RSS 不抬峰、双盘守卫、5 次 `stat` 判 3 连稳、`JAVA PROFILE`/体积校验、原子 `os.replace`、设备端临时删除、4 曲线双标注、旧 `stp_leak_*` 清理与损坏状态重置；layer 趋势、阈值/冷却/`+200` 增幅、11 文件原子快照（缺进程注释占位）、零 `.tmp` 残留；静态纯标准库/AST import 面/无 `__file__`/`awk`/`shell=True`/无凭据词表与 Go 共享向量 `s4c-freeze_4cc7f758` 对拍。
2. **ADR-0051 登记与门禁**：
   - `.venv/bin/python tools/dev/check_script_packages.py --self-test && .venv/bin/python tools/dev/check_script_packages.py`：PASS（`60 个族树与 tool_manifest.json 最新登记等价`）。
   - `.venv/bin/python tools/dev/check_tool_manifest.py --self-test && .venv/bin/python tools/dev/check_tool_manifest.py --base origin/main`：PASS（第 2 轮 `OK: tool_manifest 绿（68 族 / 380 版本条目；相对 origin/main append-only）`）。
3. **泄露与全量快速门禁**：
   - `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`：PASS（第 2 轮 `5168 个文件无真实内网主机地址`；夹具统一 `dev-demo-01`、`198.51.100.10`、`https://stp.example.invalid`）。
   - `.venv/bin/python scripts/run_gates.py check:quick`：PASS（`[OK] check:quick (19 gates)`，含 `env-inventory`、`ruff`、`knip`、`gov-surface`、`tool-manifest`、`compileall`、`pollution` 等）。首次运行 `knip` 因主检出 `frontend/node_modules` 缺 `openapi-typescript`（package-lock 声明但目录缺失）失败，执行 `npm install --no-save --prefer-offline --ignore-scripts openapi-typescript@7.13.0` 补齐本地 `node_modules`（未改 `package.json`/`package-lock.json`）后复跑全绿。

### 第 2 轮返修验证（第 1 轮独立复核 `#4778#issuecomment-8297709571` R1）

- **R1 修复**：`/data/aee_exp/db_history` 与 `/data/vendor/aee_exp/db_history` 改为直接 `cat` 普通文本读取（不前置 `[ -e ]`），基线快照记录行序列/行计数/长度/SHA-256，重启后比较新增非空行（含相同内容再追加、多行追加、尾部新行）与哈希变化；`No such file or directory` 视为空内容，`Permission denied`/其他非零错误置 `unverified`；`/data/aee_exp` 与 UNISOC 两目录继续按目录成员比较。`tool_manifest.json` 移除未合入旧条目后重新 `--register custom_freeze_recovery 1.0.0`（sha `daee3aa8e18f...`），`custom_memleak_monitor`/`custom_layer_leak_monitor` 条目与 SHA 未变。
- **夹具修正与回归**：FakeAdb 把两条 `db_history` 建模为真实普通文本文件（`cat` 返回文本、`ls -1A` 返回文件名、`on_kill.history_append` 追加），新增 7 例回归：两条 db_history 路径各追加合法 10 列 `Java (JE)` 记录（目录成员与 DropBox 不变）、`cat` Permission denied → `unverified`、文件缺失 ENOENT 视为空内容 → `verified`、相同内容再追加/两行追加/尾部新行准确累加 `crash_delta`。
- **实跑**：
  - `.venv/bin/python scripts/run_pytest.py backend/agent/tests/test_custom_4c_scripts.py tests/test_adr0051_phase2a.py -q`：PASS（`52 passed in 65.75s`）。
  - 裸 `/usr/bin/python3 -I`：`importlib` 导入 `custom_freeze_recovery.py` 成功（`_safe_step_key("s4c-freeze") == "s4c-freeze_4cc7f758"`）；以 `-I` 连续执行 3 拍得到 `confirming → recovered(crash_detected) → confirming`（exit 0，无第三方依赖）。
  - `.venv/bin/python tools/dev/check_script_packages.py --self-test && .venv/bin/python tools/dev/check_script_packages.py`：PASS（`60 个族树与 tool_manifest.json 最新登记等价`）。
  - `.venv/bin/python tools/dev/check_tool_manifest.py --self-test && .venv/bin/python tools/dev/check_tool_manifest.py --base origin/main`：PASS（`68 族 / 380 版本条目；相对 origin/main append-only`）。
  - `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`：PASS（`5168 个文件无真实内网主机地址`）。
  - `.venv/bin/python scripts/run_gates.py check:quick`：PASS（`[OK] check:quick (19 gates)`）。

## Revisit

- L4 在 `15.201` 实测若发现 `dumpsys activity service` 的 `mQsExpanded` 字段形态随 Android 版本再变，必须同步更新冻结核验脚本与夹具后登记新版本（1.0.0 不可原地修改）。
- 若 memleak 的 2–3 拍 hprof 抓取在真实 `timeout_seconds=600` 下因 `am dumpheap`+`adb pull` 大文件（100MB+）常态超时，优先评估 `_STABLE_SIZE_MAX_WAIT_S`/`_DUMP_TIMEOUT_S`/`_PULL_TIMEOUT_S` 与 `timeout_seconds` 调优并登记新版本，不得在单拍内放宽 3 连稳或缓冲校验。
- 若后续需要把 `systemui_restarted_by_4c` 扩展到其他自愈事件名，必须在 `#4767` §2.3 共享向量与 U1 Go `Custom4CEvent` 消费口径同步后发新脚本版本，不得只改脚本侧硬编码。
- 若真实设备上 `dumpsys meminfo` 表头新增/重排列导致动态定列失真，须以实例 `dumpsys meminfo` 输出补夹具并登记新版本，保留「缺 `Rss Total` 回退 `Pss Total`」兜底。
