# #3075 收口：ScanRunner/EvidenceUploader 只认包引用，退役旧路径键（2026-12-25）

Status: implemented
Class: architecture

## Decision

按 `docs/governance/transitions.json` 的 `dedup-scan-env-fallback-window` 终态出口，移除 Start-Log-Scan 的 env 路径回退，把包引用变成唯一配置通道：

- `backend/agent/scan_runner.py::configure` 移除 `STP_DEDUP_SCAN_PYTHON/_SCRIPT` 的 `os.getenv` 回退；优先级收敛为「显式传参 > `STP_DEDUP_SCAN_PACKAGE_REF` + `tools_cache`」，包未配置或核验失败保持未配置（fail-closed）。
- `backend/agent/evidence_uploader.py::_resolve_aee_extract_tool` 移除 `STP_DEDUP_SCAN_SCRIPT` 候选；只在解析成功的包根 `tools/aee_extract/aee_extract` 定位可执行文件，包未配置或缺失返回 `None` 并按既有可观测降级。
- `backend/services/agent_env_sync.py` 从 `_AGENT_SCOPED_ENV_KEYS` 移出 `STP_AGENT_DEDUP_SCAN_{PYTHON,SCRIPT}`，从 `AGENT_PATH_ENV_KEYS` 移出 `STP_DEDUP_SCAN_{PYTHON,SCRIPT}`；将四个键加入 `RETIRED_ENV_KEYS`、`docs/development/environment-variables.md` §6 与 `tests/test_removed_env_keys.py::MIN_LEDGER_KEYS`，随热更新从主机 `.env` 清除旧行。
- 同步清理 `.env*.example`、`docs/design/01-execution-pipeline.md`、`docs/design/2026-storage-roles-and-aliases.md`、`docs/operations/agent-version-and-hot-update.md`、`docs/operations/linux-first-initial-migration-checklist.md` 等引用面（历史 ADR/验收/评审与部署计划按同行 `已移除` 标注），更新 `tool_cache.py` 失败语义措辞并重跑 `env_inventory.py --write`。
- 控制面 merge 的 `STP_BACKEND_DEDUP_SCAN_*` 与 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` 源键保持不变。

## Alternatives

- **保留 C3 env 回退到全机队 100% 收敛**：弃——生产 `env.backend` 已设置 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF=Start-Log-Scan/2.1.2-runtime-20261224`，38 台空闲主机已逐台验证包入口、`aee_extract` 与日志；忙碌主机会跳过热更新，继续保留 env 回退只延长在途技术债，且新代码在未配包时 fail-closed 可观测。
- **暂时保留 `EvidenceUploader` 的 env 候选**：弃——该候选会掩盖包内 `aee_extract` 缺失或包引用回归，并让已退役键在证据链继续有读取点；2.1.2-runtime 包含可执行 `aee_extract`，包根解析是单一事实源。
- **只删读取点、不进 `RETIRED_ENV_KEYS`**：弃——主机 `.env` 旧行会永久残留（#3356 的删键通道），且与 §6 台账双向相等判据失同步。

## Verification

- 生产控制面 `env.backend` 已设置 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF=Start-Log-Scan/2.1.2-runtime-20261224`；站点包 `Start-Log-Scan/2.1.2-runtime-20261224.tar.gz` sha256 `a4fa800260c636f7f31f32483a74b3c63d4e786690ba52414de6173ed76f7d47` 已登记发布。
- 2026-12-24/25 逐台探针（38 台空闲主机）：Agent `.env` 含 `STP_DEDUP_SCAN_PACKAGE_REF=Start-Log-Scan/2.1.2-runtime-20261224`，`tools_cache/Start-Log-Scan/2.1.2-runtime-20261224/.stp-verified` 与包 sha 一致，包内 `venv/bin/python`、`start_log_scan.py`、`tools/aee_extract/aee_extract`（0755）与 `pkglist.txt`（sha `f9d65250…`）在位，`start_log_scan.py -h` rc=0 且含 `--clean-dec`，`EvidenceUploader._resolve_aee_extract_tool` 返回包根 `aee_extract`，Agent 日志有 `scan_runner_package_active tool=Start-Log-Scan@2.1.2-runtime-20261224`。
- 其余 38 台在线主机因存在活跃作业被 hot-update 跳过（含 `.66` 主机的 15 个在途作业）；`.15` 主机在第二轮热更新成功，但后续连接/探针遭遇 `BadHostKeyException`（主机 SSH key 与 `known_hosts` 不一致），按约定不阻塞本收口，待主机侧确认后补验。
- 测试与门禁（本 PR 修改后实跑）：`tests/test_removed_env_keys.py`、`tests/test_env_inventory.py`、`tests/test_env_key_drift.py`、`tests/test_env_example_parity.py`、`tests/test_transitions_registry.py`、`backend/agent/tests/test_scan_runner.py`、`test_scan_runner_package_ref_3075.py`、`test_b11_u4_evidence_dec.py`、`test_tool_cache.py`、`backend/tests/services/test_agent_env_sync.py`、`test_host_updater.py`、`test_dedup_scan_merge.py`、`backend/tests/api/test_dedup_scan_endpoints.py`、`env_inventory.py --check`、`check_transitions.py`、`ip-leak`、`alembic-immutability`、`invariant-diff`、`pollution`。`scripts/run_gates.py check:quick` 在工作树跑到 `knip` 失败（缺独立 frontend `node_modules`；`eslint`/`tsc` 借用主检出依赖单独通过，属工作树前端依赖环境问题，本次无前端改动），其余 Python quick 门禁单独运行除 `openapi-drift` 因 `openapi-typescript` 缺失外全部通过。
- `docs/governance/transitions.json` 的 `dedup-scan-env-fallback-window` 本 PR 保持 `active`：仅更新 `what` 记录代码收口与 38 台验证状态；待本 PR 合入、部署/热更新清理主机旧键并完成余下主机收敛后，另以证据转 `done`。

## Revisit

- 本 PR 合入并部署后，确认生产 `env.backend` 可清理无读取点的旧无前缀 `STP_DEDUP_SCAN_{PYTHON,SCRIPT}`（控制面已只读 `STP_BACKEND_DEDUP_SCAN_*`），并确认 4 个退役键从已热更新主机 `.env` 清除（`STP_ENV_RETIRED_REMOVED` 回执）。
- 对余下忙碌主机在空闲窗口继续 hot-update；`.15` 主机 key 变更需核实后补验包引用；全机队通过后把 `dedup-scan-env-fallback-window` 转 `done` 并附证据。
