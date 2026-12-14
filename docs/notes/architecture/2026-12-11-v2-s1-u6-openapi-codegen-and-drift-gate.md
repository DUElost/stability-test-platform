# V2-S1-U6：FastAPI OpenAPI 3.1 唯一契约、自动生成 TS 类型与 `openapi-drift` 门禁（ADR-0078 D1）

Status: implemented
Class: architecture

日期：2026-12-11
关联决策：[ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)（D1）

## Decision

落地 OpenAPI 3.1 机器真源与前后端零漂移闭环：

1. **导出与漂移校验工具（`tools/dev/export_openapi.py`）**：
   - 顶层仅依赖 Python 标准库（裸 Python 安全，不触发 `ModuleNotFoundError`）；
   - `--write` 在隔离纯净子进程（`TESTING=1`、`STP_API_DOCS_ENABLED=1`、占位 `DATABASE_URL`，绝不读取生产 `.env.backend`）中调用 `fastapi_app.openapi()`，按 `sort_keys=True` 确定性写入 `contracts/openapi/openapi.json`，并调用 `openapi-typescript --alphabetize` 生成 `frontend/src/utils/api/generated/schema.d.ts`；
   - `--check` 校验 OpenAPI 3.1 规范格式化、实时后端 ↔ `openapi.json`（`--require-live`）以及 `openapi.json` ↔ `schema.d.ts`（`--require-ts`）字节级零漂移；`--self-test` 做红绿双向变异自证。
2. **前端强类型轻客户端（`frontend/src/utils/api/v2Client.ts`）**：
   - 直接引用 `generated/schema.d.ts` 中的 `paths` / `components`，零手写重复接口（不在 `types.ts` 新增副本）；
   - 覆盖当前全部 V2 业务端点（`artifacts` 预签名/完成/健康、`telemetry` 主机 presence、`admission` 准入评估），复用 `apiClient` 的 HttpOnly Cookie / CSRF / 401 刷新与 `unwrapApiResponse`，并挂载于 `api.v2`。
3. **双端 CI 与本地门禁合流**：
   - `scripts/run_gates.py` 新增 `openapi-drift`（接入 `check:quick` / `check:pr` / `check:full`，本地同时启用 `--require-live --require-ts`）；
   - `.github/workflows/ci.yml` 的 `lint` job（Node + 裸 Python）运行 `--self-test` + `--check --require-ts`（并在 `tools/dev/check_governance_surface.py` `GATE_TO_CI_ANCHOR` S5x 登记配对）；
   - `.github/workflows/ci.yml` 的 `pr-agent-tests` job（完整后端依赖环境）运行 `--check --require-live` 与 `tests/test_openapi_drift.py`，保证任一后端 Pydantic Schema 变更未刷新契约即在 PR 阶段确定性拦截。

## Alternatives

- **备选 A：CI 中仅在 `lint` 做离线校验，不做实时后端 `fastapi_app.openapi()` 比对**——放弃。`lint` 是裸 Python 环境，跳过实时导出会让后端改字段而漏跑 `--write` 逃逸；把 `--require-live` 落入已有完整后端依赖的 required `pr-agent-tests` job，零额外装包耗时即可实现端到端强拦截。
- **备选 B：引入 `openapi-fetch` 作为前端第二套 HTTP 客户端**——放弃。平台 `apiClient`（Axios）已沉淀 HttpOnly Cookie、跨标签 Web Locks 401 刷新、CSRF 与 `ApiError` 分类；用生成的 `schema.d.ts` 类型直接约束 `apiClient` 包装层，零新增运行时依赖且完全复用既有安全闭环。

## Verification

- `env -i /usr/bin/python3 tools/dev/export_openapi.py --self-test`（裸系统 Python 红绿双向自证）；
- `.venv/bin/python tools/dev/export_openapi.py --write && --check --require-live --require-ts`（实时 FastAPI ↔ `openapi.json` ↔ `schema.d.ts` 全链路字节级一致）；
- `scripts/run_pytest.py tests/test_openapi_drift.py tests/test_run_gates_schema_gate.py -v`；
- `npx vitest run src/utils/api/v2Client.test.ts` + `tsc --noEmit` + `eslint --max-warnings 0` + `npm run knip`；
- `scripts/run_gates.py check:quick`（全门禁含 `openapi-drift`、`gov-surface` S5x、`knip`、`tsc`、`eslint`）+ `check-internal-ip-leak.py` + `check_invariant_diff.py` + `collapse-blank-pollution.py --check`。

## Revisit

- 随竖切 2–4 新增六阶段 Plan / 根任务树 / 双平台 JIRA 交付等 V2 端点时，每次变更执行 `python tools/dev/export_openapi.py --write` 同步契约并在 `v2Client.ts` 增加薄封装；竖切 4 按域把存量 `frontend/src/utils/api/types.ts` 收敛为 `schema.d.ts` 重导出并退役手写定义。
