# V2-S5 U4：可移植外部 Agent Skill（v2-plan-trigger）与零依赖标准库薄脚本

Status: implemented
Class: architecture
Date: 2026-12-30
Requirement: `V2-S5-U4`（#4683 v1.3 / #4688）
Related ADRs: [ADR-0058](../../adr/ADR-0058-planned-batch-execution.md), [ADR-0059](../../adr/ADR-0059-contract-and-sop-writing-conventions.md), [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md), [ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)

- **批次 / 单元**：批次 `V2-S5`（Track B）收官单元 U4（#4683 v1.3 / #4688）
- **范围**：严格限定 4 个新增路径（`.claude/skills/v2-plan-trigger/SKILL.md`、`.claude/skills/v2-plan-trigger/scripts/v2_trigger.py`、`tests/test_v2_trigger_skill_cli.py`、本 Agent Note）；零触碰 `backend/`、`frontend/`、`agent-go/`、`contracts/`、Alembic 迁移及其他既有 Skill。

## Decision

基于 `origin/main@1d457a0be`（U1a–U3 已全部合入）落地无前端原生六阶段触发的可移植外部 Agent Skill 与零依赖标准库薄脚本：

1. **Skill 契约与全流程 SOP（`.claude/skills/v2-plan-trigger/SKILL.md`）**：
   - 通过既有 `.agents/skills -> ../.claude/skills` 符号链接自动暴露给全部 Harness；
   - 满足 S7 frontmatter（`name: v2-plan-trigger`、`description` 非空且明确触发时机；采用单行双引号 YAML，兼顾 S7 正则检查与标准 YAML 解析器）；
   - 按 ADR-0059 写作约定统一使用「必须 / 不得 / 建议 / 可以」，一步一动作，警告前置在 `dispatch` 与高危关停分支之前；
   - 覆盖 6 段闭环：环境变量鉴权前置 → `catalog`/`devices` 发现（`v2_enabled=false` 中止）→ 高危参数硬门禁（固件 `object_key` / 64-hex `sha256`、`vbus_slot`、活跃 `wifi` 顶层 `network_pool_id`、MTBF `suite_id`、禁止 `skip_disarm` 与嵌套 `params_json`、稳定性 Stage 2 默认 `sync_device_time@1.0.1` `Asia/Shanghai`）→ `preview` 一屏人工确认 → `dispatch` 原子派发与 HTTP 409（`V2_TRIGGER_CONFIRMATION_DRIFT` / `V2_TRIGGER_IDEMPOTENCY_CONFLICT` / 锁内设备忙碌排队拒单）显式中止重确认（吸收 U3 独立复核 C 节第 1 项分诊）→ 交回 `plan_run_id`、`monitor_url`、`delivery_url` 给既有 V2-S4 前端页面观测；
   - 示例地址统一使用 `https://stp.example.invalid`（或 RFC 5737 `198.51.100.10`），示例串号使用 `dev-demo-01`，避免触发 `check-internal-ip-leak.py` 的私有 IPv4 与 12–24 位混合串号规则。
2. **零第三方依赖薄脚本（`.claude/skills/v2-plan-trigger/scripts/v2_trigger.py`）**：
   - 仅导入 Python 标准库（`argparse`、`json`、`os`、`re`、`sys`、`typing`、`urllib`），兼容 Python 3.10+ 并在 `python -I -S` 隔离模式下可直接运行；
   - 对齐真实后端契约：`POST /api/v1/auth/token` 使用 `Content-Type: application/x-www-form-urlencoded` 表单体并解析裸 `TokenOut`（不解 `ApiResponse` 外壳）；`/api/v2/triggers/*` 仅发送 `Authorization: Bearer <access_token>`（禁用 CookieHandler 与重定向，规避 CSRF 摩擦与跨源凭据泄漏）并解包 `ApiResponse`；
   - 覆盖 `catalog`、`devices`（`urllib.parse.urlencode(..., doseq=True)` 生成无 `[]` 重复查询参数）、`preview`（文件或 stdin JSON 透传）、`dispatch`（发请求前本地强校验 `--fingerprint` 或 payload 内非空 `confirmation_fingerprint`，冲突/缺失即退出码 `2` 且零 HTTP 请求；支持 `--idempotency-key`）；
   - 所有 HTTP 请求严格单发、零自动重试；对 HTTP 409（退出码 `3`，且剥离异常服务端可能回吐的 `confirmation_fingerprint`）与 HTTP 503（退出码 `4`）输出结构化中止提示；
   - 全出口脱敏：字典敏感键（`password`/`passwd`/`pwd`/`secret`/`token`/`authorization`/`credential`/`api_key`/`private_key`）与文本内已知凭据/`Bearer` 头均替换为 `***REDACTED***`；拒绝非 `http`/`https` 或内嵌 `user:pass@` 的 `STP_BASE_URL`。
3. **离线契约测试（`tests/test_v2_trigger_skill_cli.py`）**：
   - 无需 PG/NATS，随 required CI `pr-agent-tests` 的仓库级离线子集自动执行；
   - 覆盖 AST 零第三方依赖 + `-I -S` 自检、S7 frontmatter + YAML 解析 + `.agents/skills` symlink 同源 + `check-internal-ip-leak.py` 复用扫描、真实本地 `ThreadingHTTPServer` 验证 `form-urlencoded` 鉴权与零 Cookie Bearer 请求、4 子命令闭环、`v2_enabled=false` 提示、重复查询参数无 `[]`、缺/冲突指纹零请求拦截、409 漂移/幂等冲突与 503 单发中止、409 指纹剥离与凭据脱敏。

## Alternatives

- **复用仓库 `httpx` / `requests` / `pydantic` 编写脚本**：外部 Agent 环境不一定安装控制面依赖，违背可移植 Skill 目标；改为纯 Python 标准库实现。
- **在脚本内遇到 HTTP 409 时自动重调 `preview` 并重试 `dispatch`**：会静默绕过操作员对变更后目标池/参数的一屏确认，违背 #4683 安全契约与 U3 复核 C 节分诊结论；改为单发即中止并提示人工重新预览确认。
- **脚本先调用 `GET /api/v1/auth/login` 走 Cookie 会话**：会引入 Cookie 持久化与 `CSRFOriginMiddleware` 同源头依赖；改为 `POST /api/v1/auth/token` 表单换 Bearer token，无 Cookie 摩擦。
- **`SKILL.md` 用 YAML `>-` 折叠块写 `description`**：虽然能通过 `check_governance_surface.py` S7 正则，但易让轻量 frontmatter 解析器只读到 `>-` 字面量；改为单行双引号字符串以兼容所有 Harness。

## Verification

- `/home/debian13/stability-test-platform/.venv/bin/python scripts/run_pytest.py tests/test_v2_trigger_skill_cli.py tests/test_source_scan_anchor_ratchet.py -v`：**18 passed in 20.23s**（含 `v2_trigger_skill_cli` 8 项与源扫描否定断言锚点棘轮 10 项；首轮 CI `pr-agent-tests` 曾因 `SKILL.md` 禁用词裸 `assert ... not in` 触发 #2639 棘轮，已改为 `SourceGuard.of_repo_path(...).anchored("name: v2-plan-trigger")` + `assert_absent(...)` 修复）。
- `/home/debian13/stability-test-platform/.venv/bin/python -m ruff check tests/test_v2_trigger_skill_cli.py .claude/skills/v2-plan-trigger/scripts/v2_trigger.py`：`All checks passed!`。
- `/home/debian13/stability-test-platform/.venv/bin/python tools/dev/check_governance_surface.py --check --base origin/main`：通过（`[OK] 治理面结构检查通过（阻塞项全绿：S1–S15、S5x）`，含 S7 与 S10）。
- `/home/debian13/stability-test-platform/.venv/bin/python tools/dev/check-internal-ip-leak.py --check`：通过（`5132 个文件无真实内网主机地址`）。
- 专项静态检查：`compileall`、`py_compile` 通过；`lint-imports --no-cache` C1–C5 **5 kept, 0 broken**；`tools/dev/check_sync_db_ratchet.py` **77 / 77**（V2 同步鉴权引用 0）。
- `/home/debian13/stability-test-platform/.venv/bin/python scripts/run_gates.py check:quick`（首轮提交前）：`schema-at-head` WARN（未配置 `DATABASE_URL` 跳过）、`env-inventory` 通过（373 个读取名）、`ruff` 通过（`All checks passed!`）；随后在 `eslint` 处报 `sh: 1: eslint: not found`（退出码 `1`，因独立 worktree 未安装 `frontend/node_modules`，且主工作树 `frontend/node_modules/.bin/openapi-typescript` 亦缺失）；远端 CI 6 项 required checks 以最新提交结果为准。

## Revisit

- 本 PR 合入后进入 `#4682` + `#4683` 联合 `15.201` L4 实机与外部 Agent 验收（届时以真实外部 Agent 加载 `v2-plan-trigger` 走通 `catalog/devices → preview → dispatch` 含 1 次 409 漂移实测，并核验 U3 复核 C 节留档的 `preview.queueable_blockers` 与 `dispatch` 锁内 `busy/queued` 拒单口径）。
- 若后端 `/api/v1/auth/token` 或 `/api/v2/triggers/*` 路径、外壳或错误码契约演进，需同步更新 `v2_trigger.py`、`SKILL.md` 与 `tests/test_v2_trigger_skill_cli.py`。
- 如果外部 Agent 环境出现不支持 Python 3.10 或需支持 mTLS 客户端证书的场景，再评估扩展 `v2_trigger.py` SSL 配置参数（当前按最小方案不提前引入）。
