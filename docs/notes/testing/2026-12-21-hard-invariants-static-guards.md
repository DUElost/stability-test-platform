# 将两条纯散文硬不变量升格为离线静态守卫（P2）

Status: implemented
Class: testing

## Decision

对 `AGENTS.md`「硬不变量」节全部 8 条规则做了一次「规则 ↔ 机器守卫」代码实测盘点，并将其中两条完全依赖散文自觉的规则升格为纯 AST 离线根测试 [`tests/test_hard_invariants_static_guards.py`](../../../tests/test_hard_invariants_static_guards.py)（零 DB 依赖，毫秒级运行，不改动 S11 锚定的 `AGENTS.md` 原文）：

### `AGENTS.md` 硬不变量守卫覆盖盘点（2026-12-21）

| 硬不变量 | 既有机器守卫 | 本次处置 |
|---|---|---|
| ASGI `socketio.ASGIApp` 与原生 WS 并存 | `backend/tests/test_event_hub_and_ws_v2.py` | 保持 |
| V1 `lifecycle` / V2 六阶段 & Plan 不存 lifecycle | `test_pipeline_validator*`、`test_plan_step_timeout_contract.py` | 保持 |
| NATS / Redis 瞬时态边界 | 架构分层与服务测试（语义判断类） | 保持（不强行静态化） |
| 生产 cookie / SameSite / CSRF guard | 后端安全/CSRF 与告警指标测试 | 保持 |
| `default_params` 不可原地修改 & 发布单元 append-only | `check_tool_manifest.py`、`test_api_4xx_advice_has_real_exit.py`、`test_seed_default_params_face_3289.py` | 保持 |
| 前端新端点强制 OpenAPI 生成 | `openapi-drift`（`check:quick` 必填） | 保持 |
| **Pydantic 只使用 v2 API** | 无（实测生产代码已 0 处 v1 残留，但无门禁拦回流） | **新增 AST 守卫**（报错直接指明 v2 替代品） |
| **新建数据库业务表名使用单数** | 无（实测 `backend/models/` 恰有 7 张复数表，与 `05-data-model.md` 7/7 对齐） | **新增单数表名棘轮守卫**（白名单只缩不扩） |

两项新守卫均包含红/绿双向自证（`test_pydantic_v2_guard_self_test`、`test_singular_tablename_classifier_self_test`）与非空扫描下限断言，并经 `ast.parse` 节点分析通过 `#2639` 源扫描棘轮（`test_source_scan_anchor_ratchet.py`）。

## Alternatives

- **删掉 `AGENTS.md` 里对应的硬不变量句子**：否决——`AGENTS.md`「硬不变量」节由 `check_governance_surface.py` S11 逐字锚定，且作为会话首轮的架构定位仍有导引价值；本次目标是为纯散文不变量补齐机器护栏而非改动 S11 契约。
- **直接把检查塞进 `scripts/run_gates.py` 新增独立 gate**：否决——作为离线根测试放入 `tests/` 即可随根测试套件运行，无需新增脚本入口或改 CI 映射矩阵，维护成本最低。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py tests/test_hard_invariants_static_guards.py tests/test_source_scan_anchor_ratchet.py tests/test_offline_subset_guard.py -q` → **21 passed**（含 4 项新守卫用例与红/绿双向自证、`#2639` 源扫描棘轮与离线子集守卫）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4899 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 若未来历史复数表经显式迁移重命名为单数或退役，棘轮会提醒同步从 `_PLURAL_TABLE_EXCEPTIONS` 与 `docs/design/05-data-model.md` 移除；
- 若出现合理的新单数英文表名恰好以 `s` 结尾被 `_looks_plural_table_name` 误报，在 `_SINGULAR_S_SUFFIXES` 补充该单数词尾并在自测用例追加正例即可。
