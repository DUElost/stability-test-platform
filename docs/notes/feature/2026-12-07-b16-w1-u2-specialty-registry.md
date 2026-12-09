# B16 W1-U2：稳定性专项分类注册表、种子迁移、快照冻结与无状态草稿前置合成

Status: implemented
Class: feature

## Decision

承接批次载体 [#4388](https://github.com/DUElost/stability-test-platform/issues/4388)（Track B Wave 1 单元 `W1-U2`，关联 `#4182`），落地已接受的 [ADR-0072](../../adr/ADR-0072-specialty-registry-and-plan-contract.md) v1.0 全量后端与类型契约：

1. **共享纯契约注册表（ADR-0072 D1 / ADR-0054 C6）**：新增 `backend/agent/contracts/specialty_registry.py`（零 ORM/服务/I/O 导入，`MappingProxyType` 不可变字典），定义 8 个规范专项（`mtbf`、`power-cycle`、`monkey`、`sleep`、`gpu`、`aging-ddr`、`flash`、`ops`）的显示名、排序、默认离线策略、默认模板与标准公共前置软契约（对齐 `log_prepare@1.2.0`）。
2. **幂等种子迁移（ADR-0072 D1.2 / D5.4）**：新增 Alembic 迁移 `d20261207a1b2_seed_aging_ddr_and_flash_specialties.py`（`down_revision = d20261207c3e4`，已对齐合入的 `#4404` 保持唯一线性 head），`ON CONFLICT (key) DO NOTHING` 补插 `aging-ddr`（`sort_order=6`）与 `flash`（`sort_order=7`），不静默修改任何存量 `plan.specialty_id`。
3. **既有消费方收敛与快照冻结（ADR-0072 D2）**：
   - `backend/api/routes/pipeline.py` 的 `KNOWN_SPECIALTY_KEYS` 改从 `specialty_registry` 派生；
   - `aging_ddr.json` 迁至 `specialty_key="aging-ddr"`，`flash_unisoc.json` 与 `flash_unisoc_bsl.json` 迁至 `specialty_key="flash"`（其余 10 套模板不动）；
   - `backend/services/script_tags.py` 将 `aging_ddr_*` 归类至 `("aging-ddr",)`、`flash_*` 归类至 `("flash",)`；
   - `backend/services/plan_run_offline_policy.py` 从注册表派生默认离线预期与默认异常离线阈值，保持任意标签下的脚本级离线回退（如 `monkey + flash_firmware → (True, 0)`）与显式 `max_offline_seconds`（含 `0`）覆写优先级，并优先读取快照冻结的 `plan_snapshot["plan"]["specialty_key"]`（历史缺键快照沿既有活表回退链读取）；
   - `backend/services/plan_dispatcher_core.py::build_plan_snapshot` 在 `snapshot["plan"]` 中冻结 `specialty_key`。
4. **安全门禁零改写 + 软警告 + 无状态草稿前置合成 + `/specialties` 兼容扩展（ADR-0072 D3 / D4）**：
   - 保持 ADR-0030 v1.8（按启用 `mtbf_*` 判套件）、ADR-0061（按启用 init 足迹判归还形态，`powercycle_adb` 保持合法）与 ADR-0068（`powercycle_adb` 维持 `uncovered_host_adb`）完全不变；
   - 新增 `backend/services/plan_contract.py` 提供非阻断 `contract_warnings`（接入 `PlanOut`）与纯无状态草稿前置合成 `POST /api/v1/plans/sync-standard-presteps-draft`（仅登录可读、零 DB 写入、升级过期前置至控制面最高活跃推荐版本并保留自定义参数、遵守 `clean_env`/`monkey_setup`/`gpu_setup` 后置 `log_prepare` 顺序、排除 `flash`/`ops`/空专项、幂等）；
   - `GET /api/v1/specialties` 保留既有 3 字段（`key / display_name / sort_order`，不含 `id`）并附加只读 `contract`；
   - 同步 `frontend/src/utils/api/types.ts` 与 `frontend/src/utils/api/plans.ts`。

## Alternatives

- **在 `resolve_run_offline_policy` 维持调用方活表 `specialty_key` 优先于快照 `plan.specialty_key`，或把显式冻结 `None` 混同为历史缺键**：均会导致修改 `Plan.specialty_id` 后历史 `PlanRun` 的离线策略随之漂移，违背 ADR-0072 D2.2；改为按 `"specialty_key" in plan_meta`（及顶层兼容）区分显式冻结 `None` 与缺键历史快照，仅历史缺键快照才回退活表入参。
- **在 `StandardPrestepSpec` 直接以模块级 `MappingProxyType` 作为 dataclass 字段默认值**：Python 3.13 放行但在 CI 目标 Python 3.11 报 `ValueError: mutable default <class 'mappingproxy'>`（第 1 轮复核实证阻断）；改用 `field(default_factory=_empty_params)` 并补单测守卫所有字段默认值可哈希或走 `default_factory`。
- **把软警告和草稿合成直接内联在 `backend/api/routes/plans.py`**：会增大路由文件复杂度，改为独立模块 `backend/services/plan_contract.py`，路由仅做 Schema 校验与响应编排。

## Verification

- `.venv/bin/python scripts/run_pytest.py tests/test_agent_import_boundary.py backend/tests/api/test_pipeline_templates_stages.py backend/tests/services/test_plan_run_offline_policy.py backend/tests/services/test_plan_barrier_timeout.py -q`（60 passed）；
- `unset TEST_DATABASE_URL && TESTING=1 JWT_SECRET_KEY=test-secret .venv/bin/python scripts/run_pytest.py backend/tests/api/test_adr0072_specialty_registry_w1_u2.py backend/tests/migration/test_adr0072_specialty_seed_migration.py backend/tests/api/test_pipeline_templates_stages.py backend/tests/services/test_plan_run_offline_policy.py tests/test_agent_import_boundary.py -q`（40 passed，含真 `postgres:16` 空库 `alembic upgrade head` 8 专项等价与降级/重升幂等）；
- `backend/tests/api/test_plans_api.py`、`backend/tests/services/test_b15_u1_snapshot_freeze.py`、`backend/tests/test_schema_sync_guard.py` 回归全绿；
- `backend/agent/tests/` 本地 `env -i` 下运行结果：3,945 passed, 2 skipped, 1 failed（`test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails`，宿主环境相关、与本单改动无关，远端 `pr-agent-tests` 待 CI 回绿）；
- `.venv/bin/python scripts/run_gates.py check:quick`（16/16 gates PASS）+ `tools/dev/check-internal-ip-leak.py --check -q`（exit 0）。

## Revisit

- 本 PR 按 ADR-0058 D9 保持 `draft` 交独立复核工作面审查；复核通过后由 Owner 转为 `ready` 进 FIFO 队列合入；
- 后续 Wave 2-U3 前端 `PlanListPage` / `PlanEditPage` 直接消费本单元交付的 `GET /api/v1/specialties` `contract`、`PlanOut.contract_warnings` 与 `POST /api/v1/plans/sync-standard-presteps-draft`。
