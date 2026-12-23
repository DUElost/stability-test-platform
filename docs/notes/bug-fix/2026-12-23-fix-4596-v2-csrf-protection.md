# 扩展 CSRFOriginMiddleware 覆盖 /api/v2/* 写端点并放行 stp-exporter 回调（Closes #4596）

Status: implemented
Class: bug-fix

## Decision

按 `#4596`（`#4611` 第一梯队单元 T1-1）修复 `/api/v2/*` Cookie 鉴权写接口绕过 `CSRFOriginMiddleware` 的 P0 安全缺口（违反 `AGENTS.md` 硬不变量「生产类环境必须满足 secure cookie、受限 SameSite 和 CSRF guard」）：

1. **默认保护前缀扩展为元组**（`backend/api/middleware/csrf.py`）：`DEFAULT_PROTECTED_PREFIX = ("/api/v1/", "/api/v2/")`；`protected_prefix` 入参同时接受单 `str`（向后兼容，归一为单元素元组）与 `tuple[str, ...]`，按前缀集合匹配；内部属性归一为 `self.protected_prefixes`。
2. **放行 `X-STP-Exporter-Token` 请求头**（与 `Authorization: Bearer`、`X-Agent-Secret` 同级）：`stp-exporter` 的 `POST /api/v2/delivery/exports/{id}/{claim,render-final-xls,complete}` 回调不携带 Cookie，端点内 `verify_exporter_token` 仍做常量时间共享密钥核验；浏览器跨站无法预置自定义头（CORS `allow_headers` 亦未放行该头），空值头不放行。
3. **同步指标描述**（`backend/core/metrics.py:1063`）：`stability_csrf_rejected_total` 描述更新为 `/api/v1/* and /api/v2/*`。
4. **不改 `backend/main.py`**：`CSRFOriginMiddleware` 以默认参数挂载，扩展默认常量即对真实中间件栈生效（`/api/v2/*` 已在 `#4536`/`#4543`/`#4592`/`#4613` 下存在 Cookie 鉴权写端点）。
5. **新增 `tests/test_csrf_origin_middleware_v2.py`**（无 DB 纯逻辑/离线，落根 `tests/` 走 PR required `pr-agent-tests`）：
   - 隔离反例：`/api/v2/*` 的 POST/PUT/PATCH/DELETE 恶意 `Origin` / 缺失 `Origin`+`Referer` / 外站 `Referer` / `Origin: null` 均 403；白名单 `Origin`/`Referer` 放行；`X-STP-Exporter-Token` 放行（含空值反例）；`Bearer`/`X-Agent-Secret` 仍放行；单 `str` `protected_prefix` 与自定义元组向后兼容；`/api/v2/*` 拒绝计入指标。
   - 离线全路由契约：展开真实 `fastapi_app.routes`（兼容 FastAPI 0.14x 惰性 `_IncludedRouter` 与 `Mount`）的全部非安全方法 `/api/*` 路由，断言路径前缀全部落入 `CSRFOriginMiddleware` 有效保护集或显式豁免白名单（当前为空）；含 `/api/v3/*` 反例与 `include_router` 展开自证，防止未来新 API 版本静默逃逸。
   - 真实 `backend.main` 中间件栈端到端：对 `#4592` stale export cancel（`POST /api/v2/delivery/exports/{id}/cancel`）与 `#4613` abort（`POST /api/v2/plan-runs/{id}/abort`）验证恶意/缺失 `Origin` 返 403、白名单 `Origin` 穿过 CSRF 到达鉴权依赖返 401；三个 `stp-exporter` 回调在恶意 `Origin` 下仅凭 `X-STP-Exporter-Token` 穿过 CSRF（坏 token 返路由 401 `delivery_exporter_unauthorized`）。
6. **同步既有测试断言**（`backend/tests/test_telemetry_v2_api.py`）：`POST /api/v2/admission/evaluate/1` 未认证请求现先被 CSRF 403 拦截，测试改为携带白名单 `Origin` 后断言到达鉴权依赖仍返 401，保持「要求 agent 鉴权」的原意。

影响面：所有 `POST/PUT/PATCH/DELETE /api/v2/*` 浏览器 Cookie 请求必须携带白名单 `Origin` 或 `Referer`；`Bearer`、`X-Agent-Secret`、`X-STP-Exporter-Token` 非浏览器凭据照常放行。

## Alternatives

- **把保护前缀放宽为单个 `/api/`**：否决——会把未来未评审的 `/api/v3/*` 或非版本化 `/api/*` 一并纳入，且跳过「新增 API 版本必须显式登记」的可审计性；方案明确 v1+v2 元组。
- **在 `backend/main.py` 显式传入 `protected_prefix=("/api/v1/", "/api/v2/")`**：未采纳——方案要求不改 `main.py`，默认常量作为单一事实源并由全路由契约测试锚定。
- **逐路由豁免 exporter 回调**：否决——需要维护易漂移的路由白名单并削弱默认保护；放行专用请求头与既有 `Bearer` / `X-Agent-Secret` 同级，端点自身校验共享密钥。
- **仅保留隔离单测**：否决——无法阻止下次新增 `/api/v3/*` 写路由再次静默绕过 CSRF；全路由契约测试把该风险永久封死。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py tests/test_csrf_origin_middleware_v2.py -q` → `38 passed`
- `./scripts/project_python.sh scripts/run_pytest.py tests/ -q` → `2866 passed, 20 skipped`（504.65s；后台采集始于新增最后一条路由展开反例前，新增用例另由上一行定向复跑覆盖）
- `./scripts/project_python.sh scripts/run_pytest.py backend/tests/test_csrf_origin_middleware.py -q` → `18 passed`
- `./scripts/project_python.sh scripts/run_pytest.py backend/tests/test_telemetry_v2_api.py -q` → `3 passed`（修前该文件 1 failed：`POST /api/v2/admission/evaluate/1` 由 401 变 403，适配白名单 `Origin` 后通过）
- `./scripts/project_python.sh scripts/run_pytest.py backend/tests/test_artifacts_v2_api.py backend/tests/test_delivery_export_v2.py backend/tests/test_delivery_export_v2_precanary.py backend/tests/test_delivery_v2.py backend/tests/test_abort_v2.py backend/tests/test_monitoring_v2.py backend/tests/test_event_hub_and_ws_v2.py backend/tests/test_db_overload_response_2959.py backend/tests/test_unhandled_exception_log_3042.py backend/tests/test_api_docs_switch.py backend/tests/test_rate_limiter.py backend/tests/test_admission_v2.py -q` → `140 passed, 4 skipped`
- `./scripts/project_python.sh -m ruff check backend/api/middleware/csrf.py backend/core/metrics.py tests/test_csrf_origin_middleware_v2.py backend/tests/test_telemetry_v2_api.py` → `All checks passed!`
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check` → `通过：4961 个文件无真实内网主机地址`
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → 直接复用主检出旧 `frontend/node_modules`（`knip 6.44.2` 且缺 `openapi-typescript`）在 `knip` 处 pre-existing 失败；临时将 worktree `frontend/node_modules` 指向依赖完整的 sibling worktree（`knip 6.48.0` + `openapi-typescript 7.13.0`，跑完恢复原链接）后 **`[OK] check:quick (19 gates)`**
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- `docs/adr/ADR-0024-browser-session-security-hardening.md` 与部分设计文档仍只写 `/api/v1/*` 保护范围；本次 scope 限定仅改 `csrf.py`、`metrics.py` 与测试，文档口径同步留待后续文档单（不阻塞本次安全止血）。
- 若未来新增 `/api/v3/*` 或非版本化 `/api/*` 写路由，全路由契约测试会阻断合入；届时须显式扩展 `DEFAULT_PROTECTED_PREFIX` 或在 `tests/test_csrf_origin_middleware_v2.py` 的 `EXEMPT_UNSAFE_API_ROUTES` 登记理由。
