# 修复展锐封包固件缺 deltanv 半砖与模板误 pin（#4597 / #4611 T1-2）

Status: implemented
Class: bug-fix

## Decision

按 `#4597` 与 `#4611` v1.1 T1-2 条款，在不原地修改已发布单元（ADR-0051）的前提下收口
`flash_firmware_unisoc@1.0.9` 缺陷：

1. **发布单元演进**：保留 `tool_manifest.json` 中 `flash_firmware_unisoc@1.0.9` 条目与
   已发布包不变，仅在 manifest 将其翻为 `retired: true`；从族树登记新版本
   `flash_firmware_unisoc@1.0.10`（`package_sha256=8265fe715727b53079e04c77ec32dfc5102af6dc023851aaa49d1098800d7931`）。
2. **`1.0.10` 兼容存量已封包固件并补刷前预检**：
   - `image_for` / `flash_partitions` / `spl_decision` 支持 `fallback_fw_dir`，`run()` 传入
     源固件目录 `fw_dir`（与 BSL `1.0.12` 同口径）；存量封包 `unisoc_fastboot` profile
     缺 `deltanv.bin` 时回退源目录取镜像，不再在刷完 `super` 后报 `image missing` 滞留 fastboot。
   - 新增 `preflight_required_images` 与 `_planned_partitions`（与 `flash_partitions` 共用同一
     计划集合），在 `ensure_firmware` 返回本地缓存后、取主机锁/临界区握手/SPL 写/`reboot bootloader`
     之前校验全部所需镜像；缺镜像一次性列出缺失分区并报错。`flash_deltanv=false` 时被跳过的
     preserve 条目不在计划集合中，因此放行缺 `deltanv.bin`。`metrics.image_preflight` 记录预检结果。
3. **`stage_firmware_manifest.py` 白名单放行 deltanv**：`collect_unisoc_fastboot_relpaths`
   参照同文件 BSL `_load_bsl_flash_spec` 仅放行 `fid in _DELTANV_IDS` 或 partition 前缀命中
   `_DELTANV_PREFIXES`、且 `not _is_protected_partition(part)`、含非空镜像路径的条目；其余
   `preserve=true` 保护分区（`prodnv` / `miscdata` 等）仍排除。
4. **模板回退与滞后豁免**：`backend/schemas/pipeline_templates/flash_unisoc.json` 的 pin 从尚未
   发布/入库的 `1.0.9` 回退到已 active 的 `1.0.8`；同时在
   `tests/test_pipeline_template_script_pins_2865.py` 的 `EXCEPTIONS` 登记
   `script:flash_firmware_unisoc -> 1.0.8`（含 `#4597` 与可达删除条件：`1.0.10` `--publish` +
   `POST /api/v1/scripts/scan` 激活后追平并删除）。同步更新 `backend/agent/tests/test_flash_critical_section_u6_4206.py`
   中陈旧的模板 pin 精确断言 `1.0.9 -> 1.0.8`。
5. **回归测试**：新增不经 `identity_ensure_firmware` `autouse` mock 遮蔽的
   `backend/agent/tests/test_flash_firmware_unisoc_sealed_4597.py`（真实 `run()` 驱动旧封包回退源目录、
   缺镜像刷前失败不进 fastboot、`flash_deltanv=false` 放行缺 `deltanv.bin`），并在
   `backend/agent/tests/test_firmware_manifest_b10_u1.py` 覆盖新封包 fastboot profile 含
   `deltanv.bin` 且不含 `prodnv`/`miscdata`（含受保护分区与缺镜像路径反例）。

## Alternatives

- **原地修改 `1.0.9` 或重新打 `1.0.9` 包**：否决——违反 ADR-0051 不可变发布单元契约，且
  `1.0.9` 已有在库条目与审计语义。
- **只修 `stage_firmware_manifest.py` 不补回退/预检**：否决——NFS 上存量封包固件已有旧
  `staging_manifest.json`，不会自动重封；新刷机仍会在 `super` 之后失败。
- **在 fastboot profile 笼统放开全部 `preserve=true` 分区**：否决——会把 `prodnv`、`miscdata`
  等受保护 NV 分区纳入包与刷写面，扩大设备个体数据被覆盖的风险。
- **模板继续 pin `1.0.9` 等发布**：否决——`1.0.9` 严禁发布且未在 script 表 active，pin 它会令
  新建 Plan 全 422；按 `script-versioning.md` 回退 `1.0.8` + 登记 `EXCEPTIONS` 是唯一合规过渡。

## Verification

- `./scripts/project_python.sh tools/dev/check_script_packages.py` → `[OK] check_script_packages：57 个族树与 tool_manifest.json 最新登记等价`
- `./scripts/project_python.sh tools/dev/check_tool_manifest.py --base origin/main` → `OK: tool_manifest 绿（65 族 / 356 版本条目；相对 origin/main append-only）`
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_pipeline_template_script_pins_2865.py tests/ -q` → **7 passed**（pytest 对「文件 + 其父目录」参数只收集显式子集；另单独实跑 `tests/` 全量见下行）
- `./scripts/project_python.sh scripts/run_pytest.py tests/ -q` → **2839 passed, 20 skipped**（提交后跑，含 `test_payload_root_clean_3112.py` 与 `test_pipeline_template_script_pins_2865.py`）
- 定向回归（`test_flash_firmware_unisoc_sealed_4597.py`、`test_flash_firmware_unisoc.py`、
  `test_firmware_manifest_b10_u1.py`、`test_flash_critical_section_u6_4206.py`、
  `test_flash_firmware_b10_u4.py`、`test_pipeline_template_script_pins_2865.py`）→ **94 passed**
- `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/ -q` → **4042 passed, 2 skipped, 1 failed**：
  失败为 `test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails`（本机
  `/etc/udev/rules.d/99-ttyacms.rules` 存在真实 ttyACM `MODE=0666` 规则，测试未隔离
  `_udev_rule_form` 读取面；与本 PR 改动无关，属存量宿主环境失败）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → 在 `knip` 阶段失败：
  `openapi-typescript` 报 unused devDependency/unlisted binary；本 PR 未改 `frontend/`，
  且复用主检出 symlink `node_modules` 中 knip 为 6.44.2（lockfile 要求 6.48.0），属共享依赖陈旧；
  `knip` 之后的 gate 未执行，标为 pending
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 合入后按 `#4611` §三 2a–2c：严禁对 `flash_firmware_unisoc@1.0.9` 执行 `--publish` / `scan`；
  对 `1.0.10` 执行站点 `--publish` + `POST /api/v1/scripts/scan` 确认 active 后，单开轻量追 pin PR
  将 `flash_unisoc.json` 追平至 `1.0.10` 并删除 `EXCEPTIONS["script:flash_firmware_unisoc"]`。
- 既有展锐刷机 Plan 重指 `1.0.10` 前按 `#4611` §三 2d 单独请 Owner 确认。
- 若发现生产已误发布/激活 `1.0.9` 或存在在途引用，按 `#4611` §四 安全停止并报告 Owner。
