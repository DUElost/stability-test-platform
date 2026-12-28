# V2 控制面纯异步鉴权依赖与同步 DB 棘轮加严（Refs #4624 / #4608）

Status: implemented
Class: bug-fix

## Decision

按 `#4624`（批次 V2-PreCanary-Fix）U1 与 §1 M1（`#4608-8`）收口 V2 控制面鉴权链间接借用同步 DB 池的缺陷（ADR-0074 D2）：

1. **新增纯异步鉴权依赖（`backend/api/routes/auth.py`）**：新增 `get_current_user_async`、`get_current_active_user_async`、`require_admin_async`，经 `Depends(get_async_db)` + `authenticate_token_async` 执行签名/type/exp → `sub` PK → `is_active` → `ver` 会话纪元全链路校验；完整保持同步版的 Cookie/Bearer 提取顺序（`Authorization: Bearer` 优先，缺失时回落 `ACCESS_COOKIE_NAME`）、401/403 状态码、detail 文案与 `WWW-Authenticate` 头。
2. **切换 3 个 V2 路由（`delivery_v2.py`、`monitoring_v2.py`、`abort_v2.py`）**：全部端点由 `Depends(get_current_active_user)` 切换为 `Depends(get_current_active_user_async)`；业务行为与 OpenAPI 契约不变。
3. **同步迁移 4 个既有 V2 路由测试**（`backend/tests/test_{abort_v2,delivery_export_v2,delivery_v2,monitoring_v2}.py`）：`dependency_overrides` 改为 `get_current_active_user_async`。
4. **加严 `tools/dev/check_sync_db_ratchet.py`**：对 `backend/api/routes/*.py` 中非 `LEGACY_SYNC_DB_FILES` 的 V2 路由（文件名 `*_v2.py`、顶层 `APIRouter(prefix="/api/v2...")`、或路由装饰器首参数路径字面量以 `"/api/v2"` 开头），静态禁止以 `ast.ImportFrom`（含 `as` 别名）、`ast.Name` 或 `ast.Attribute` 引用同步 `get_current_user` / `get_current_active_user` / `require_admin`；不误伤 `LEGACY_SYNC_DB_FILES` 中 `prefix="/api/v1"` 的 `plan_run_devices_v2.py`。按 `#4624` §3.1 守卫契约实现有限 5 红 / 4 绿清单并内置进 `--self-test`，同时对支持形态以外无法静态判定前缀/路径的动态路由形状在引用同步鉴权时 fail-closed 标 `manual_classify:*`；`tests/test_sync_db_ratchet.py` 覆盖真实路由与 CLI 阻断接线。
5. **新增反例单测（`tests/test_v2_async_auth_dependencies.py`）**：覆盖有效 Cookie/Bearer 与优先级、无效/过期 token、停用用户、`ver` 不匹配、非 admin 403、与同步依赖的 HTTP 契约等价，以及把同步 `get_db` override 为立即抛错哨兵后请求三组 V2 路由全程零触发（并校验三组路由全部端点依赖图不含同步入口）。

## Alternatives

- **在路由内临时改为 `AsyncSessionLocal()` 自建会话**：否决——绕开 FastAPI 依赖注入与测试 override，且未复用 `authenticate_token_async` 单一校验面，仍可能重复引入同步调用；方案明确要求 `Depends(get_async_db)`。
- **在守卫中同时拦截所有 `from backend.api.routes.auth import *` 或在运行时反射跟踪**：未采纳——超出 `#4624` §3.1 有限输入形态清单；按 `docs/development/ai/methods/guard-unit-acceptance.md` 不为扩大输入形态而扩张守卫，运行时语义由异步路由集成测试与 `get_db` 哨兵承担。
- **一次性迁移 V1 路由到异步鉴权**：否决——超出 Appetite；`#4624` §6 明确不迁移 V1 既有路由（`#4624` §8 #3 已留痕）。

## Verification

- `./scripts/project_python.sh tools/dev/check_sync_db_ratchet.py --self-test` → `[OK] check_sync_db_ratchet self-test 通过（... V2 同步鉴权 5 红 4 绿 + 动态前缀 fail-closed）`
- `./scripts/project_python.sh tools/dev/check_sync_db_ratchet.py` → `[OK] sync-db-ratchet 通过：存量同步 DB 消费方 77 / 77 个文件（共扫描 410 个控制面生产文件，零新增回流；V2 同步鉴权引用 0）`
- `./scripts/project_python.sh scripts/run_pytest.py tests/ -q` → `2798 passed, 20 skipped`（含新增 `tests/test_v2_async_auth_dependencies.py` 与 `tests/test_sync_db_ratchet.py` 守卫用例）
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_sync_db_ratchet.py tests/test_v2_async_auth_dependencies.py -q`（补入 fail-closed 分支后的定向复跑）→ `17 passed`
- `./scripts/project_python.sh scripts/run_pytest.py backend/tests/test_abort_v2.py backend/tests/test_delivery_export_v2.py backend/tests/test_delivery_v2.py backend/tests/test_monitoring_v2.py -q`（`unset TEST_DATABASE_URL`，testcontainers 隔离 PG）→ `47 passed, 1 skipped`（skip 为未设 `STP_TEST_NATS_URL` 的真实 NATS 用例）
- `./scripts/project_python.sh -m ruff check <changing files>` → `All checks passed!`
- `./scripts/project_python.sh tools/dev/export_openapi.py --check --require-live` → `[OK] openapi-drift 通过（live-backend；282 路径 / 587 Schemas，零漂移）`
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **失败于 `knip`**：本地共享 `frontend/node_modules`（经主检出符号链接）为陈旧依赖（installed `knip 6.44.2`、缺 `openapi-typescript`，而本 worktree `package.json`/lock 要求 `knip ^6.47.0` 与 `openapi-typescript ^7.13.0`）；主检出直接运行同一 `knip` 命令同样失败，与本 PR diff 无关。其后逐项运行剩余 13 个 gate（compileall / layering / orphan-models / gov-surface / ai-work / god-files / inner-imports / tool-contract-fixture / tool-manifest / transitions / proto-drift / sync-db-ratchet / openapi-drift），除 `openapi-drift --require-ts` 因同一缺失 `openapi-typescript` 二进制作跳过外全部 `[OK]`；`export_openapi.py --check --require-live` 实跑零漂移（见上）。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- 待 CI（含 `openapi-drift` 的 `--require-ts` 与 lint 的 `knip`）以锁文件安装依赖后复核；本机 worktree 依赖链接自陈旧的主检出 `node_modules`，后续可在主检出更新依赖后再跑 `check:quick`。
- 后续 V1 纯异步鉴权收口单可复用本 PR 的 `get_current_active_user_async` / `require_admin_async`，并扩展守卫到对应 V1 路由（不在 `#4624` U1 范围内）。
