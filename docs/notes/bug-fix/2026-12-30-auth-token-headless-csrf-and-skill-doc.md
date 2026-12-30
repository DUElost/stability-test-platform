# #4747 无头客户端 `POST /api/v1/auth/token` CSRF 放行与 `v2-plan-trigger` 示例修正

Status: implemented
Class: bug-fix
Date: 2026-12-30
Related: #4747, #4682, #4683, #4688

## Decision

本变更收口 #4747 记录的三项问题，修改范围限定在 5 个路径：

1. **`backend/api/middleware/csrf.py`**：
   - 保持 `DEFAULT_PROTECTED_PREFIX = ("/api/v1/", "/api/v2/")` 不变；
   - 仅当 `method == "POST"` 且 `path == "/api/v1/auth/token"` 且请求头同时不含 `Origin`、`Referer`、`Cookie`（按请求头名存在性判定，空值同样视为存在）时放行；
   - 安全依据：`/api/v1/auth/token`（`backend/api/routes/auth.py` 的 `issue_token`）仅凭表单凭据换发 JSON Bearer token，不读取也不写入 Cookie；任何浏览器跨站 `POST` 都会携带 `Origin`（或 `null`）、`Referer` 或 `Cookie`，因此携带任一上述请求头的请求仍走既有同源白名单校验并默认返回 HTTP 403 `CSRF check failed`；
   - 发 Cookie 的 `/api/v1/auth/login` 与全部 `/api/v2/*` 写接口保持原 403 保护，不放松任何前缀或 Cookie 写接口。
2. **`backend/tests/test_csrf_origin_middleware.py`**：
   - 在 `_build_app` 增加 `/api/v1/auth/token` 与 `/api/v1/auth/login` 路由，补充正反例：无 `Origin`/`Referer`/`Cookie` 的 `POST /api/v1/auth/token` 返回 200 且不增加拒单指标；带恶意/`null`/空值 `Origin`、恶意/空值 `Referer`、或带 `Cookie`（含空值及叠加恶意来源头）均返回 403 `CSRF check failed`；无浏览器头的 `POST /api/v1/auth/login` 仍返回 403 `CSRF check failed`。
3. **`tests/test_csrf_origin_middleware_v2.py`**：
   - 保持 `EXEMPT_UNSAFE_API_ROUTES = {}` 不变；补充经真实 `fastapi_app` 中间件栈验证无头无 Cookie `POST /api/v1/auth/token` 穿过 CSRF 到达表单校验（返回 422 而非 403 `CSRF check failed`），带恶意 `Origin`、恶意 `Referer`、带 `Cookie` 缺 `Origin` 以及无头 `POST /api/v1/auth/login` 仍返回 403 `CSRF check failed` 的离线回归测试。
4. **`.claude/skills/v2-plan-trigger/SKILL.md`**：
   - 从默认声明式示例 JSON 中移除未配网络消费步骤的孤立 `"network_pool_id": 1`，并明确规则：如果操作员启用活跃 `wifi` 网络池并传入顶层 `network_pool_id`，Agent 必须在 `steps` 中同步配置启用的网络消费步骤（例如 `script:setup_network`、`script:connect_wifi` 或 `script:monkey_setup`），否则控制面返回 HTTP 422 `NETWORK_POOL_REQUIRES_NETWORK_STEP`；
   - 补充两项运维规则：调用内网控制面实例时，执行者必须清理 `HTTP_PROXY` 与 `HTTPS_PROXY` 或将目标主机加入 `NO_PROXY`；如果步骤包含 `setup_network` 或 `teardown_network`，操作员必须确认目标主机的 `STP_PYTHON_BIN` 具备 Agent Python 依赖（例如 `pydantic`）。

本次变更未触碰 `v2_trigger.py`、`auth.py`、`main.py`、`frontend/`、`agent-go/` 或 Alembic 迁移。

## Alternatives

- **将 `/api/v1/auth/token` 整体豁免出 `CSRFOriginMiddleware`**：放弃。整体豁免会放行携带 `Cookie` 或恶意 `Origin`/`Referer` 的浏览器跨站请求；按请求头存在性收窄为「无 `Origin`、无 `Referer`、无 `Cookie`」可以把放行面严格限定在非浏览器无头客户端。
- **在 `v2_trigger.py` 伪造 `Origin` 请求头绕过 CSRF**：放弃。伪造 `Origin` 依赖控制面 `CORS_ORIGINS` 白名单配置且违背最小本质修复原则，同时会让其他合法无头脚本继续命中 403。
- **在 `SKILL.md` 默认示例 JSON 中补入 `setup_network` 步骤**：放弃。默认示例保持最小无网络池形态，避免未准备 WiFi 池的操作员直接照抄失败；改为移除孤立 `network_pool_id` 并明确启用池时必须配对网络消费步骤。

## Verification

- `/home/debian13/stability-test-platform/.venv/bin/python scripts/run_pytest.py backend/tests/test_csrf_origin_middleware.py tests/test_csrf_origin_middleware_v2.py tests/test_v2_trigger_skill_cli.py`：`76 passed, 2 warnings in 9.60s`（`EXIT_PYTEST=0`；2 条 warning 均为既有 `StarletteDeprecationWarning` 与 `backend/services/jira_issue_parser.py` `SyntaxWarning`）。
- `/home/debian13/stability-test-platform/.venv/bin/python tools/dev/check_governance_surface.py --check --base origin/main`：`[OK] 治理面结构检查通过（阻塞项全绿：S1–S15、S5x）`（`EXIT_GOV=0`）。
- `/home/debian13/stability-test-platform/.venv/bin/python tools/dev/check-internal-ip-leak.py --check`：`[ip-leak] 通过：5145 个文件无真实内网主机地址`（`EXIT_IP=0`）。
- `/home/debian13/stability-test-platform/.venv/bin/python scripts/run_gates.py check:quick`：`schema-at-head` WARN（未配置 `DATABASE_URL` 跳过）、`env-inventory` 通过（373 个读取名）、`ruff` 通过（`All checks passed!`）；随后 `eslint` 报 `sh: 1: eslint: not found`（`EXIT_QUICK=1`，独立 worktree 未安装 `frontend/node_modules`，本次未改动 `frontend/`）。远端 6 项 required CI 以 Draft PR 实际运行结果为准。

## Revisit

- 如果后续 `/api/v1/auth/token` 改为读取或写入任何 Cookie，维护者必须同步移除本无头放行分支并重新评估 CSRF 边界。
- 如果 `trigger_v2.py` 中 `_NETWORK_CONSUMER_ACTIONS` 集合变化，维护者必须同步更新 `.claude/skills/v2-plan-trigger/SKILL.md` 中的步骤示例。
- 如果独立部署态消除 `setup_network`/`teardown_network` 对宿主 `STP_PYTHON_BIN` 第三方依赖的依赖关系，维护者可以移除对应提示。
